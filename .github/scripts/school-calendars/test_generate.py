import contextlib
import io
import re
import signal
import socket
import ssl
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from http import HTTPStatus
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import unquote

import generate as feeds


FIXTURES = Path(__file__).with_name("fixtures")
OBSERVED = datetime(2026, 12, 31, 15, 7, 37, tzinfo=timezone.utc)


def read_capture(school):
    return (FIXTURES / f"{school}.html").read_text(encoding="utf-8")


def events_by_uid(data):
    lines = data.decode().replace("\r\n ", "").split("\r\n")
    result = {}
    for line in lines:
        if line == "BEGIN:VEVENT":
            event = {}
        elif line == "END:VEVENT":
            uid = event["UID"]
            if uid in result:
                raise ValueError("duplicate UID")
            result[uid] = event
        elif ":" in line:
            key, value = line.split(":", 1)
            if key in ("UID", "DTSTART;VALUE=DATE", "DTEND;VALUE=DATE", "SUMMARY", "DESCRIPTION", "SEQUENCE", "DTSTAMP"):
                event[key] = value
    return result


class FetchTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.build = stack.enter_context(patch.object(feeds, "build_opener"))
        self.open = self.build.return_value.open
        self.log = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.elapsed = 0
        self.clock = stack.enter_context(patch.object(feeds, "time"))
        self.clock.monotonic.side_effect = lambda: self.elapsed
        self.clock.time.side_effect = lambda: OBSERVED.timestamp() + self.elapsed
        self.clock.sleep.side_effect = self.advance

    def advance(self, seconds):
        self.elapsed += seconds

    @staticmethod
    def http_error(code, retry_after=None):
        headers = Message()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return HTTPError("https://example.invalid/", code, HTTPStatus(code).phrase, headers, io.BytesIO(b"body"))

    @staticmethod
    def page(data=b"<main></main>", content_type="text/html"):
        response = io.BytesIO(data)
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = content_type
        response.length = len(data)
        return response

    def test_lsa_repeats_same_request_after_http_connection_and_read_failures(self):
        forbidden = self.http_error(403)
        truncated = self.page()
        truncated.length += 1
        self.open.side_effect = [forbidden, URLError(ConnectionResetError("example detail")),
                                 truncated, self.page()]
        self.assertEqual("<main></main>", feeds.fetch("lsa"))
        self.build.assert_called_once_with(feeds.NoRedirects)
        request = self.open.call_args.args[0]
        self.assertEqual([call(request, timeout=25)] * 4, self.open.call_args_list)
        self.assertEqual(feeds.SOURCES["lsa"], request.full_url)
        self.assertEqual("GET", request.get_method())
        self.assertEqual([("User-agent", "my-collection-school-term-dates/1.0")], request.header_items())
        self.assertIsNone(feeds.NoRedirects().redirect_request(request, None, 302, "", {}, "/other"))
        self.assertEqual([call(20), call(60), call(120)], self.clock.sleep.call_args_list)
        self.assertEqual(["LSA HTTP 403, retrying in 20s", "LSA ConnectionResetError, retrying in 60s",
                          "LSA IncompleteRead, retrying in 120s"], self.log.getvalue().splitlines())
        self.assertTrue(forbidden.closed and truncated.closed)

    def test_bgs_retries_transient_errors(self):
        failures = [self.http_error(code) for code in (408, 429, 500, 502, 503, 504)]
        failures.extend([TimeoutError(), URLError(socket.gaierror(socket.EAI_AGAIN, "temporary"))])
        for failure in failures:
            with self.subTest(failure=failure):
                self.open.side_effect = [failure, self.page()]
                self.assertEqual("<main></main>", feeds.fetch("bgs"))
                self.assertEqual(feeds.SOURCES["bgs"], self.open.call_args.args[0].full_url)
                self.clock.sleep.assert_called_once_with(20)
                self.clock.sleep.reset_mock()

    def test_permanent_errors_fail_on_first_attempt(self):
        failures = [("bgs", self.http_error(403)), ("lsa", self.http_error(401)),
                    ("lsa", self.http_error(302)), ("bgs", self.http_error(404)),
                    ("lsa", self.http_error(501)), ("bgs", URLError(ssl.SSLCertVerificationError())),
                    ("lsa", URLError(socket.gaierror(socket.EAI_NONAME, "not found")))]
        for school, failure in failures:
            with self.subTest(school=school, failure=failure):
                self.open.side_effect = [failure]
                with self.assertRaises(OSError) as result:
                    feeds.fetch(school)
                self.assertIs(failure, result.exception)
        self.clock.sleep.assert_not_called()
        self.assertEqual("", self.log.getvalue())

    def test_retry_after_extends_but_never_shortens_normal_delay(self):
        later = format_datetime(OBSERVED + timedelta(seconds=91), usegmt=True)
        past = format_datetime(OBSERVED - timedelta(seconds=60), usegmt=True)
        for value, expected in [("075", 75), (later, 91), ("3", 20), (past, 20), ("invalid", 20), ("-1", 20)]:
            with self.subTest(value=value):
                self.elapsed = 0
                self.open.side_effect = [self.http_error(429, value), self.page()]
                feeds.fetch("bgs")
                self.clock.sleep.assert_called_once_with(expected)
                self.clock.sleep.reset_mock()

    def test_retry_after_that_leaves_no_time_preserves_original_error(self):
        for header in ("310", format_datetime(OBSERVED + timedelta(seconds=400), usegmt=True), "9" * 5000):
            with self.subTest(header=header[:30]):
                self.elapsed = 0
                failure = self.http_error(503, header)

                def fail(request, timeout):
                    self.advance(20)
                    raise failure

                self.open.side_effect = fail
                with self.assertRaises(HTTPError) as result:
                    feeds.fetch("lsa")
                self.assertIs(failure, result.exception)
        self.clock.sleep.assert_not_called()

    def test_request_timeout_is_limited_by_remaining_budget(self):
        self.open.side_effect = [self.http_error(503, "325"), self.page()]
        feeds.fetch("bgs")
        self.assertEqual([25, 5], [c.kwargs["timeout"] for c in self.open.call_args_list])
        self.clock.sleep.assert_called_once_with(325)

    def test_budget_expiring_during_sleep_preserves_original_error(self):
        self.clock.sleep.side_effect = lambda seconds: self.advance(seconds + 310)
        failure = self.http_error(503)
        self.open.side_effect = [failure]
        with self.assertRaises(HTTPError) as result:
            feeds.fetch("lsa")
        self.assertIs(failure, result.exception)
        self.assertEqual(1, self.open.call_count)

    @unittest.skipUnless(hasattr(signal, "setitimer"), "workflow request timer requires POSIX")
    def test_request_timer_interrupts_a_stalled_read(self):
        page = self.page()

        def stall(size):
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            self.assertGreater(remaining, 0)
            self.assertLessEqual(remaining, 25)
            signal.raise_signal(signal.SIGALRM)

        with patch.object(page, "read", side_effect=stall):
            self.open.side_effect = [page, self.page()]
            self.assertEqual("<main></main>", feeds.fetch("lsa"))
        self.assertTrue(page.closed)
        self.clock.sleep.assert_called_once_with(20)
        self.assertEqual(0, signal.getitimer(signal.ITIMER_REAL)[0])

    def test_invalid_responses_fail_without_retry(self):
        wrong_status = self.page()
        wrong_status.status = 206
        oversized = self.page(b"a" * (2 * 1024 * 1024 + 1))
        oversized.length = None
        for page in (wrong_status, self.page(content_type="text/plain"), oversized, self.page(b"\xff")):
            with self.subTest(page=page):
                self.open.side_effect = [page]
                with self.assertRaises(ValueError):
                    feeds.fetch("lsa")
                self.assertTrue(page.closed)
        self.clock.sleep.assert_not_called()

    def test_cli_preserves_both_files_and_final_failure_message(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
                sys, "argv", ["generate.py", "lsa", "--output-dir", directory]):
            out = Path(directory)
            with contextlib.redirect_stdout(io.StringIO()):
                feeds.update("lsa", read_capture("lsa"), out, OBSERVED)
            before = {p.name: p.read_bytes() for p in out.iterdir()}
            self.assertEqual({"lsa.ics", "lsa-no-school.ics"}, set(before))
            cases = [([self.http_error(403) for _ in range(4)], "HTTP Error 403: Forbidden", 4),
                     ([self.http_error(503), self.page(b"<main>")], "missing or incomplete main element", 2)]
            for responses, final, attempts in cases:
                self.open.reset_mock()
                self.open.side_effect = responses
                with self.assertRaises(SystemExit) as result:
                    feeds.main()
                self.assertEqual(1, result.exception.code)
                self.assertEqual(attempts, self.open.call_count)
                self.assertEqual("LSA refresh failed: " + final, self.log.getvalue().splitlines()[-1])
                self.assertEqual(before, {p.name: p.read_bytes() for p in out.iterdir()})


class CalendarTest(unittest.TestCase):
    def generate(self, school, html=None, previous=None, now=OBSERVED):
        years = feeds.parse(school, read_capture(school) if html is None else html)
        revisions = feeds.previous_revisions(school, previous) if previous else {}
        return feeds.render(school, years, revisions, now)

    def test_lsa_year_tabs_and_staggered_start(self):
        years = feeds.parse("lsa", read_capture("lsa"))
        self.assertEqual({2026: 23, 2027: 20}, {year: len(rows) for year, rows in years.items()})
        groups = {e.title: e for e in years[2026]}
        self.assertEqual(date(2026, 9, 1), groups["Module 1"].start)
        self.assertEqual(date(2026, 10, 16), groups["Module 1"].last)
        self.assertEqual(date(2026, 9, 1), groups["Return for Year 7 and Year 12"].start)
        self.assertEqual(date(2026, 9, 2), groups["Return for all year groups"].start)
        self.assertFalse(any("Return for" in e.title for e in years[2027]))
        self.assertEqual(date(2026, 8, 27), min(e.start for e in years[2026]))
        self.assertEqual(date(2028, 7, 21), max(e.last for e in years[2027]))

    def test_bgs_inclusive_cross_year_ranges_and_overlap(self):
        years = feeds.parse("bgs", read_capture("bgs"))
        self.assertEqual({2026: 28, 2027: 26}, {year: len(rows) for year, rows in years.items()})
        covered = {e.title for e in years[2026] if e.start <= date(2026, 11, 2) <= e.last}
        self.assertEqual({"Autumn Term 2", "Autumn half-term", "INSET day (students not in school)"}, covered)
        wire = events_by_uid(self.generate("bgs"))
        holiday = wire["bgs-2026-t2-break.1@beila.github.io"]
        self.assertEqual("20261221", holiday["DTSTART;VALUE=DATE"])
        self.assertEqual("20270102", holiday["DTEND;VALUE=DATE"])
        self.assertEqual("20280104", wire["bgs-2027-t2-break.1@beila.github.io"]["DTEND;VALUE=DATE"])
        self.assertEqual("20260903", wire["bgs-2026-t1-return-group.1@beila.github.io"]["DTEND;VALUE=DATE"])
        self.assertTrue(any("Boxing Day (substitute day)" in e.title for e in years[2026]))
        self.assertEqual(date(2028, 8, 28), max(e.last for e in years[2027]))

    def test_calendar_encoding_and_prefixes(self):
        for school, count in (("lsa", 43), ("bgs", 54)):
            wire = self.generate(school)
            self.assertTrue(wire.endswith(b"END:VCALENDAR\r\n"))
            self.assertNotIn(b"\n", wire.replace(b"\r\n", b""))
            self.assertNotIn(b"\r", wire.replace(b"\r\n", b""))
            self.assertTrue(all(len(line) <= 75 for line in wire.split(b"\r\n")))
            events = events_by_uid(wire)
            self.assertEqual(count, len(events))
            for event in events.values():
                self.assertTrue(event["SUMMARY"].startswith(school.upper() + " "))
                self.assertLess(event["DTSTART;VALUE=DATE"], event["DTEND;VALUE=DATE"])
        title = "School, site; room\\1\n" + "日" * 45
        escaped = feeds.ical_text(title)
        self.assertTrue(escaped.startswith("School\\, site\\; room\\\\1\\n"))
        folded = feeds.fold("SUMMARY:" + escaped)
        self.assertEqual("SUMMARY:" + escaped, folded.replace(b"\r\n ", b"").decode())
        for line in folded.split(b"\r\n"):
            line.decode()
            self.assertLessEqual(len(line), 75)

    def test_metadata_only_update_leaves_identical_bytes(self):
        for school in ("lsa", "bgs"):
            old = self.generate(school)
            html = read_capture(school).replace("<main>", "<main><p>Page updated 1 January 2027</p>")
            html = html.replace("1st September", "1<sup>st</sup>&nbsp;September")
            self.assertEqual(old, self.generate(school, html, old, OBSERVED + timedelta(days=4)))

    def test_revisions_and_new_inset_preserve_existing_identities(self):
        old = self.generate("bgs")
        html = read_capture("bgs").replace("Tuesday 8th September 2026", "Wednesday 9th September 2026")
        revised = self.generate("bgs", html, old, OBSERVED + timedelta(days=1))
        before, after = events_by_uid(old), events_by_uid(revised)
        changes = [uid for uid in before if before[uid] != after[uid]]
        self.assertEqual(["bgs-2026-inset.2@beila.github.io"], changes)
        self.assertEqual("1", after[changes[0]]["SEQUENCE"])
        self.assertEqual("20270101T150737Z", after[changes[0]]["DTSTAMP"])
        extra = "<tr><td>Friday 4th September 2026</td><td></td></tr>"
        html = html.replace("<tr><td>Tuesday 1st September 2026</td>", extra + "<tr><td>Tuesday 1st September 2026</td>")
        inserted = events_by_uid(self.generate("bgs", html, revised))
        self.assertEqual(after, {uid: inserted[uid] for uid in after})
        self.assertEqual(1, len(inserted.keys() - after.keys()))

    def test_invalid_and_partial_sources_preserve_last_good_file(self):
        missing_bank = "<tr><td>Monday 30th August 2027 - Summer bank holiday</td><td></td></tr>"
        changes = [
            ("lsa", "Thu", "Fri"), ("lsa", "Module 6", "Module 5"),
            ("lsa", "Return for all year groups", "Return date TBC"),
            ("lsa", "Winter Break", "Updated dates"), ("lsa", "</main>", ""),
            ("bgs", missing_bank, ""),
            ("bgs", "Wednesday 2nd September - Years", "Thursday 2nd September - Years"),
            ("bgs", "Friday 1st January 2027 inclusive", "Friday 1st January 2026 inclusive"),
            ("bgs", "Monday 7th June - Thursday 22nd July", "Monday 7th June - TBC"),
            ("bgs", "</h2>", "</h2><p>Friday 8th January - extra closure</p>"),
        ]
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            for school, needle, replacement in changes:
                with self.subTest(school=school, needle=needle):
                    html = read_capture(school)
                    good = self.generate(school)
                    target = out / f"{school}.ics"
                    target.write_bytes(good)
                    self.assertIn(needle, html)
                    with self.assertRaises(ValueError):
                        feeds.update(school, html.replace(needle, replacement, 1), out, OBSERVED)
                    self.assertEqual(good, target.read_bytes())

    def test_complete_source_can_withdraw_an_inset_day(self):
        old = self.generate("bgs")
        inset = "<tr><td>Tuesday 8th September 2026</td><td></td></tr>"
        html = read_capture("bgs")
        self.assertIn(inset, html)
        new = self.generate("bgs", html.replace(inset, "", 1), old, OBSERVED + timedelta(days=1))
        expected = events_by_uid(old)
        del expected["bgs-2026-inset.2@beila.github.io"]
        self.assertEqual(expected, events_by_uid(new))

    def test_future_year_loss_and_expired_year_rollover(self):
        html = read_capture("bgs")
        blocks = re.findall(r'<div class="template template--accordion">.*?</table></div>', html, re.S)
        self.assertEqual(2, len(blocks))
        old = self.generate("bgs")
        for block in blocks:
            with self.assertRaisesRegex(ValueError, "previously published"):
                self.generate("bgs", html.replace(block, ""), old)
        removed = self.generate("bgs", html.replace(blocks[0], ""), old, OBSERVED.replace(year=2027))
        self.assertEqual(26, len(events_by_uid(removed)))
        self.assertTrue(set(events_by_uid(removed)) < set(events_by_uid(old)))

    def test_failed_school_cannot_block_valid_sibling_update(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            for school in ("bgs", "lsa"):
                feeds.update(school, read_capture(school), out, OBSERVED)
            old_lsa = (out / "lsa.ics").read_bytes()
            old_bgs = (out / "bgs.ics").read_bytes()
            old_lsa_off = (out / "lsa-no-school.ics").read_bytes()
            old_bgs_off = (out / "bgs-no-school.ics").read_bytes()
            with self.assertRaises(ValueError):
                feeds.update("lsa", "<main>Unavailable</main>", out, OBSERVED)
            html = read_capture("bgs").replace("Tuesday 8th September 2026", "Wednesday 9th September 2026")
            feeds.update("bgs", html, out, OBSERVED)
            self.assertEqual(old_lsa, (out / "lsa.ics").read_bytes())
            self.assertNotEqual(old_bgs, (out / "bgs.ics").read_bytes())
            self.assertEqual(old_lsa_off, (out / "lsa-no-school.ics").read_bytes())
            self.assertNotEqual(old_bgs_off, (out / "bgs-no-school.ics").read_bytes())

    def test_no_school_boundaries_weekends_and_staggered_returns(self):
        def is_off(day, periods):
            return any(e.start <= date.fromisoformat(day) <= e.last for e in periods)

        lsa = feeds.no_school_periods(feeds.parse("lsa", read_capture("lsa")))
        bgs = feeds.no_school_periods(feeds.parse("bgs", read_capture("bgs")))
        self.assertEqual((15, 20), (len(lsa), len(bgs)))
        self.assertEqual((date(2026, 8, 27), date(2026, 8, 31)), (lsa[0].start, lsa[0].last))
        self.assertEqual(date(2026, 9, 1), bgs[0].start)
        for periods in (lsa, bgs):
            self.assertFalse(is_off("2026-09-05", periods))  # Saturday within term.
            self.assertTrue(is_off("2026-10-24", periods))   # Saturday outside term.
            self.assertTrue(is_off("2027-05-03", periods))   # Bank holiday within term.
            self.assertEqual(date(2028, 8, 31), periods[-1].last)
            self.assertTrue(all(a.last + feeds.DAY < b.start for a, b in zip(periods, periods[1:])))
        self.assertFalse(is_off("2026-09-01", lsa))
        self.assertTrue(is_off("2026-09-02", bgs))
        self.assertFalse(is_off("2026-09-03", bgs))
        self.assertTrue(is_off("2026-09-08", bgs))
        self.assertTrue(is_off("2026-11-02", bgs))
        html = read_capture("bgs").replace("<td>Monday 2nd November 2026</td>", "<td></td>")
        without_inset = feeds.no_school_periods(feeds.parse("bgs", html))
        self.assertFalse(is_off("2026-11-02", without_inset))

    def test_only_the_published_bgs_years_7_and_12_restriction_counts(self):
        html = read_capture("bgs")
        day = date(2026, 9, 2)
        for note, expected in (("Year 12 and Year 7 only in school", True),
                               ("Year 7 only in school", False),
                               ("Years 7 and 11 only in school", False),
                               ("Years 7, 11 and 12 only in school", False),
                               ("Years 7 and 12 in school", False)):
            with self.subTest(note=note):
                years = feeds.parse("bgs", html.replace("Years 7 and 12 only in school", note))
                periods, _ = feeds.no_school_events(years)
                blocks = [e for e in periods if e.start <= day <= e.last]
                self.assertEqual(expected, bool(blocks))
                if expected:
                    self.assertIn(note, blocks[0].title)

    def test_bgs_cohort_reasons_link_to_the_published_attendance_rows(self):
        periods, markers = feeds.no_school_events(feeds.parse("bgs", read_capture("bgs")))
        end = next(e for year, e in markers if year == 2027 and e.slot == "summer-end")
        reason = "Years 7 and 12 only in school"
        self.assertEqual("No school · INSET day + " + reason, periods[0].title)
        self.assertEqual((date(2026, 9, 1), date(2026, 9, 2)), (periods[0].start, periods[0].last))
        self.assertEqual("Summer holiday ends · " + reason, end.title)
        for event, year, weekday in ((periods[0], 2026, "Wednesday"), (end, 2027, "Thursday")):
            label, url = event.description.splitlines()[-2:]
            self.assertEqual(f"{reason} — {year}-09-02", label)
            self.assertEqual(feeds.SOURCES["bgs"] + f"#:~:text={weekday}%202nd%20September%20%2D%20"
                             f"Years%207%20and%2012%20only%20in%20school&text={year}%2D{year + 1}", url)

    def test_summer_markers_and_separate_ordinary_closures(self):
        for school, first, last, final_start in (("lsa", 22, 2, 22), ("bgs", 21, 2, 24)):
            with self.subTest(school=school):
                years = feeds.parse(school, read_capture(school))
                ordinary, markers = feeds.no_school_events(years)
                merged = feeds.no_school_periods(years)
                summer = {(date(2027, 7, first), date(2027, 9, last)),
                          (date(2028, 7, final_start), date(2028, 8, 31))}
                self.assertEqual(summer, {(e.start, e.last) for e in merged} - {(e.start, e.last) for e in ordinary})
                self.assertEqual(len(merged) - 2, len(ordinary))
                wire = events_by_uid(feeds.render_no_school(school, (ordinary, markers), {}, OBSERVED))
                expected = {(2027, "start"): date(2027, 7, first), (2027, "end"): date(2027, 9, last),
                            (2028, "start"): date(2028, 7, final_start)}
                self.assertEqual(len(ordinary) + 3, len(wire))
                for (year, edge), when in expected.items():
                    event = wire[f"{school}-{year}-summer-{edge}.1@beila.github.io"]
                    suffix = " · INSET day" if school == "bgs" or edge == "end" else ""
                    if school == "bgs" and edge == "end":
                        suffix = " · Years 7 and 12 only in school"
                    self.assertEqual(f"{school.upper()} Summer holiday {edge}s{suffix}", event["SUMMARY"])
                    self.assertEqual(when.strftime("%Y%m%d"), event["DTSTART;VALUE=DATE"])
                    self.assertEqual((when + feeds.DAY).strftime("%Y%m%d"), event["DTEND;VALUE=DATE"])
                self.assertEqual({(p.start.strftime("%Y%m%d"), (p.last + feeds.DAY).strftime("%Y%m%d"))
                                  for p in ordinary},
                                 {(v["DTSTART;VALUE=DATE"], v["DTEND;VALUE=DATE"]) for v in wire.values()
                                  if v["SUMMARY"].startswith(school.upper() + " No school · ")})
                self.assertNotIn(f"{school}-2028-summer-end.1@beila.github.io", wire)

    def test_summer_markers_include_bank_holidays_and_inset_inside_both_terms(self):
        years = feeds.parse("bgs", read_capture("bgs"))
        periods, markers = feeds.no_school_events(years)
        old = feeds.render_no_school("bgs", (periods, markers), {}, OBSERVED)
        # These bank holidays extend both ends of the summer break.
        for year, when in ((2026, date(2027, 7, 20)), (2027, date(2027, 9, 3))):
            years[year].append(feeds.day_event("bank-extra", "Bank holiday", when))
        # A separate INSET day in the final term remains an ordinary closure.
        years[2026].append(feeds.day_event("inset", "INSET day", date(2027, 7, 16)))
        current = feeds.render_no_school("bgs", feeds.no_school_events(years),
                                         feeds.previous_revisions("bgs", old), OBSERVED + feeds.DAY)
        before, after = events_by_uid(old), events_by_uid(current)
        for edge, expected in (("start", "20270720"), ("end", "20270903")):
            uid = f"bgs-2027-summer-{edge}.1@beila.github.io"
            self.assertEqual("0", before[uid]["SEQUENCE"])
            self.assertEqual(("1", expected, "20270101T150737Z"),
                             (after[uid]["SEQUENCE"], after[uid]["DTSTART;VALUE=DATE"], after[uid]["DTSTAMP"]))
            reason = "Bank holiday" if edge == "start" else "Bank holiday + Years 7 and 12 only in school"
            self.assertEqual(f"BGS Summer holiday {edge}s · {reason}", after[uid]["SUMMARY"])
        self.assertIn(r"Years 7 and 12 only in school — 2027-09-02\nhttps://www.bexleygs.co.uk/",
                      after["bgs-2027-summer-end.1@beila.github.io"]["DESCRIPTION"])
        self.assertTrue(any(v["DTSTART;VALUE=DATE"] == "20270716" and v["SUMMARY"] == "BGS No school · INSET day"
                            for v in after.values()))
        self.assertEqual(current, feeds.render_no_school("bgs", feeds.no_school_events(years),
                         feeds.previous_revisions("bgs", current), OBSERVED + 2 * feeds.DAY))

    def test_closure_reasons_follow_the_published_dates_and_names(self):
        expected = {
            "lsa": {"20260827": "INSET day + Bank holiday", "20261017": "Autumn Break",
                    "20261219": "Christmas Break + INSET day + Bank holiday"},
            "bgs": {"20261023": "Autumn half-term + INSET day",
                    "20261219": "Christmas Holiday + Christmas Day + Boxing Day (substitute) + New Year's Day",
                    "20270326": "Easter Holiday + Good Friday + Easter Monday"},
        }
        for school, samples in expected.items():
            periods, _ = feeds.no_school_events(feeds.parse(school, read_capture(school)))
            actual = {p.start.strftime("%Y%m%d"): p.title for p in periods}
            for start, suffix in samples.items():
                self.assertEqual("No school · " + suffix, actual[start])

    def test_unlabelled_gaps_and_exact_day_summer_reasons(self):
        saturday = date(2027, 7, 24)
        weekend = feeds.Event("no-school", "No school", saturday, saturday + feeds.DAY)
        gap = feeds.Event("no-school", "No school", saturday, saturday + 2 * feeds.DAY)
        marker = feeds.day_event("summer-start", "Summer holiday starts", saturday)
        sources = [feeds.day_event("t6-break", "Summer break", saturday),
                   feeds.day_event("bank-extra", "Bank holiday – Founders' Day", saturday + feeds.DAY)]
        for event, reason, last in ((weekend, "Weekend", "2027-07-25"), (gap, "Between terms", "2027-07-26")):
            described = feeds.with_closure_reasons(event, [])
            self.assertEqual("No school · " + reason, described.title)
            self.assertEqual(f"{reason} — 2027-07-24 to {last} (inclusive)", described.description)
        plain_marker = feeds.with_closure_reasons(marker, sources)
        self.assertEqual(marker.title, plain_marker.title)
        self.assertEqual("Summer holiday starts — 2027-07-24", plain_marker.description)
        sources.extend([feeds.day_event("inset", "INSET day", saturday),
                        feeds.day_event("bank-extra", "Bank holiday – Founders' Day", saturday)])
        described = feeds.with_closure_reasons(marker, sources)
        self.assertEqual("Summer holiday starts · INSET day + Founders' Day", described.title)
        self.assertEqual("Summer holiday starts — 2027-07-24\nINSET day — 2027-07-24\nFounders' Day — 2027-07-24",
                         described.description)

    def test_description_clips_the_break_and_lists_each_generic_closure_date(self):
        first, last = date(2026, 10, 23), date(2026, 11, 2)
        closure = feeds.Event("no-school", "No school", first, last)
        sources = [feeds.Event("t1-break", "Autumn half-term", first - feeds.DAY, last + feeds.DAY),
                   feeds.day_event("inset", "INSET day", last), feeds.day_event("inset", "INSET day", first),
                   feeds.day_event("inset", "INSET day", last + feeds.DAY)]
        annotated = feeds.with_closure_reasons(closure, sources)
        self.assertEqual("No school · Autumn half-term + INSET day", annotated.title)
        self.assertEqual(["Autumn half-term — 2026-10-23 to 2026-11-02 (inclusive)",
                          "INSET day — 2026-10-23", "INSET day — 2026-11-02"], annotated.description.splitlines())

    def test_fragment_uses_the_visible_cell_and_encodes_reserved_text(self):
        html = read_capture("bgs").replace("<tr><td>Monday 3rd May 2027",
            "<tr><td>Friday 7<sup>th</sup>&nbsp;May 2027 – Founders, Staff &amp; Parents - fête</td></tr>"
            "<tr><td>Monday 3rd May 2027", 1)
        ordinary, markers = feeds.no_school_events(feeds.parse("bgs", html))
        holiday = next(e for e in ordinary if e.start == date(2027, 5, 7))
        line, url = holiday.description.splitlines()
        self.assertEqual("Founders, Staff & Parents - fête — 2027-05-07", line)
        self.assertEqual(feeds.SOURCES["bgs"] + "#:~:text=Friday%207th%20May%202027%20%E2%80%93%20"
                         "Founders%2C%20Staff%20%26%20Parents%20%2D%20f%C3%AAte&text=2026%2D2027", url)

        last_start = next(e for year, e in markers if year == 2028 and e.slot == "summer-start")
        start, term_link, inset, inset_link = last_start.description.splitlines()
        self.assertEqual(("Summer holiday starts — 2028-07-24", "INSET day — 2028-07-24"), (start, inset))
        self.assertEqual("Summer Term 2 (Monday 5th June - Monday 24th July 2028)",
                         unquote(term_link.split("#:~:text=")[1].split("&text=")[0]))
        self.assertEqual(feeds.SOURCES["bgs"] + "#:~:text=Tuesday%201st%20February%202028-,"
                         "Monday%2024th%20July%202028&text=2027%2D2028", inset_link)
        wire = feeds.render_no_school("bgs", (ordinary, markers), {}, OBSERVED)
        description = events_by_uid(wire)["bgs-2028-summer-start.1@beila.github.io"]["DESCRIPTION"]
        self.assertEqual(feeds.ical_text(last_start.description), description)

    def test_inferred_gap_links_to_both_published_term_boundaries(self):
        events = feeds.parse("lsa", read_capture("lsa"))[2026]
        terms = [e for e in events if e.slot in ("m1-term", "m2-term")]
        gap = feeds.Event("no-school", "No school", date(2026, 10, 17), date(2026, 11, 1))
        label, url = feeds.with_closure_reasons(gap, terms).description.splitlines()
        self.assertEqual("Between terms — 2026-10-17 to 2026-11-01 (inclusive)", label)
        self.assertEqual(feeds.SOURCES["lsa"] + "#:~:text=Friday%2016th%20October%202026"
                         "&text=Monday%202nd%20November%202026&text=2026%2D2027", url)

    def test_legacy_migration_and_description_only_revision(self):
        first, last = date(2026, 10, 23), date(2026, 11, 2)
        closure = feeds.Event("no-school", "No school", first, last)
        label = "Autumn, fêtes; site\\A"
        sources = [feeds.Event("t1-break", label, first, last), feeds.day_event("inset", "INSET day", last)]
        annotated = feeds.with_closure_reasons(closure, sources)
        legacy = feeds.Event(closure.slot, annotated.title, first, last)
        old = feeds.render_no_school("bgs", ([legacy], []), {}, OBSERVED)
        self.assertNotIn(b"DESCRIPTION:", old)
        migrated = feeds.render_no_school("bgs", ([annotated], []), feeds.previous_revisions("bgs", old),
                                          OBSERVED + feeds.DAY)
        uid, = events_by_uid(old)
        expected = r"Autumn\, fêtes\; site\\A — 2026-10-23 to 2026-11-02 (inclusive)\nINSET day — 2026-11-02"
        self.assertEqual(events_by_uid(migrated), {uid: dict(events_by_uid(old)[uid], DESCRIPTION=expected,
                         SEQUENCE="1", DTSTAMP="20270101T150737Z")})
        self.assertRegex(migrated, rb"DESCRIPTION:[^\r\n]+\r\n ")
        self.assertTrue(all(len(line) <= 75 for line in migrated.split(b"\r\n")))

        sources[-1] = feeds.day_event("inset", "INSET day", last - feeds.DAY)
        updated = ([feeds.with_closure_reasons(closure, sources)], [])
        revised = feeds.render_no_school("bgs", updated, feeds.previous_revisions("bgs", migrated),
                                         OBSERVED + 2 * feeds.DAY)
        new_description = expected.removesuffix("2026-11-02") + "2026-11-01"
        self.assertEqual(events_by_uid(revised), {uid: dict(events_by_uid(migrated)[uid], DESCRIPTION=new_description,
                         SEQUENCE="2", DTSTAMP="20270102T150737Z")})
        self.assertEqual(revised, feeds.render_no_school("bgs", updated, feeds.previous_revisions("bgs", revised),
                                                         OBSERVED + 3 * feeds.DAY))

    def test_new_reason_revises_one_title_without_moving_the_closure(self):
        years = feeds.parse("bgs", read_capture("bgs"))
        original = feeds.render_no_school("bgs", feeds.no_school_events(years), {}, OBSERVED)
        years[2026].append(feeds.day_event("inset", "INSET day", date(2027, 2, 16)))
        events = feeds.no_school_events(years)
        revised = feeds.render_no_school("bgs", events, feeds.previous_revisions("bgs", original),
                                         OBSERVED + feeds.DAY)
        before, after = events_by_uid(original), events_by_uid(revised)
        uid = next(k for k, e in before.items() if e["DTSTART;VALUE=DATE"] == "20270213")
        expected = dict(before)
        expected[uid] = dict(before[uid], SUMMARY="BGS No school · Spring half-term + INSET day",
                             DESCRIPTION=before[uid]["DESCRIPTION"] + r"\nINSET day — 2027-02-16",
                             SEQUENCE="1", DTSTAMP="20270101T150737Z")
        self.assertEqual(expected, after)
        self.assertEqual(revised, feeds.render_no_school("bgs", events, feeds.previous_revisions("bgs", revised),
                                                         OBSERVED + 2 * feeds.DAY))

    def test_next_advertised_year_confirms_end_and_retains_start(self):
        years = feeds.parse("lsa", read_capture("lsa"))
        partial = feeds.render_no_school("lsa", feeds.no_school_events({2026: years[2026]}), {}, OBSERVED)
        old = events_by_uid(partial)
        start = "lsa-2027-summer-start.1@beila.github.io"
        end = "lsa-2027-summer-end.1@beila.github.io"
        self.assertEqual("20270722", old[start]["DTSTART;VALUE=DATE"])
        self.assertNotIn(end, old)
        updated = feeds.render_no_school("lsa", feeds.no_school_events(years),
                                         feeds.previous_revisions("lsa", partial), OBSERVED + feeds.DAY)
        new = events_by_uid(updated)
        self.assertEqual(old[start], new[start])
        self.assertEqual("20270902", new[end]["DTSTART;VALUE=DATE"])

    def test_lsa_no_school_feed_ends_at_the_2027_summer_start(self):
        html = read_capture("lsa")
        years = feeds.parse("lsa", html)
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            feeds.update("lsa", html, out, OBSERVED)
            derived = out / "lsa-no-school.ics"
            original = derived.read_bytes()
            events = events_by_uid(original)
            last = events["lsa-2027-summer-start.1@beila.github.io"]
            self.assertEqual("20270722", last["DTSTART;VALUE=DATE"])
            self.assertEqual("20270723", last["DTEND;VALUE=DATE"])
            self.assertEqual([last], [e for e in events.values() if "Summer holiday" in e["SUMMARY"]])
            self.assertTrue(all(e["DTEND;VALUE=DATE"] <= "20270723" for e in events.values()))
            self.assertEqual(43, len(events_by_uid((out / "lsa.ics").read_bytes())))

            with patch.object(feeds, "parse", return_value={2027: years[2027]}):
                feeds.update("lsa", html, out, datetime(2027, 9, 1, tzinfo=timezone.utc))
            self.assertEqual(original, derived.read_bytes())
            self.assertEqual(20, len(events_by_uid((out / "lsa.ics").read_bytes())))

    def test_bgs_excludes_a_future_year_when_the_final_eligible_year_is_missing(self):
        years = feeds.parse("bgs", read_capture("bgs"))
        expected = feeds.no_school_events(years)
        self.assertEqual(expected, feeds.no_school_events(years, through_summer_end=2030))
        self.assertEqual(expected, feeds.no_school_events({**years, 2030: []}, through_summer_end=2030))

    def test_bgs_2030_summer_and_retirement(self):
        html = read_capture("bgs")
        parsed = feeds.parse("bgs", html)
        # Shift the fixture dates to exercise the cutoff before the school publishes these years.
        years = {year + 3: [replace(e, start=e.start.replace(year=e.start.year + 3),
                                    last=e.last.replace(year=e.last.year + 3), refs=()) for e in events]
                 for year, events in parsed.items()}
        years[2029].append(feeds.day_event("bank-extra", "Bank holiday", date(2030, 7, 20)))
        restricted = next(e for e in years[2030] if e.cohort_day_off)
        later = date(2030, 9, 6)
        years[2030].append(replace(restricted, start=later, last=later))
        start = "bgs-2030-summer-start.1@beila.github.io"
        end = "bgs-2030-summer-end.1@beila.github.io"
        observed = datetime(2030, 1, 10, tzinfo=timezone.utc)
        publications = [{2029: years[2029]}, years, {2030: years[2030]}]
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(feeds, "parse", side_effect=publications):
            out = Path(directory)
            derived, raw = out / "bgs-no-school.ics", out / "bgs.ics"
            feeds.update("bgs", html, out, observed)
            partial = events_by_uid(derived.read_bytes())
            self.assertEqual("20300720", partial[start]["DTSTART;VALUE=DATE"])
            self.assertNotIn(end, partial)
            self.assertEqual("20300721", max(e["DTEND;VALUE=DATE"] for e in partial.values()))

            feeds.update("bgs", html, out, observed + feeds.DAY)
            final = derived.read_bytes()
            complete = events_by_uid(final)
            self.assertEqual(partial, {uid: event for uid, event in complete.items() if uid != end})
            self.assertEqual(("20300902", "20300903"), (complete[end]["DTSTART;VALUE=DATE"],
                                                       complete[end]["DTEND;VALUE=DATE"]))
            self.assertEqual("BGS Summer holiday ends · Years 7 and 12 only in school", complete[end]["SUMMARY"])
            self.assertTrue(any(e["DTSTART;VALUE=DATE"] == "20300906" and e["SUMMARY"] == "BGS " + restricted.title
                                for e in events_by_uid(raw.read_bytes()).values()))

            feeds.update("bgs", html, out, datetime(2030, 9, 3, tzinfo=timezone.utc))
            self.assertEqual(final, derived.read_bytes())
            self.assertEqual(len(years[2030]), len(events_by_uid(raw.read_bytes())))

    def test_event_order_and_original_term_calendar_bytes(self):
        for school in ("lsa", "bgs"):
            years = feeds.parse(school, read_capture(school))
            terms = feeds.render(school, years, {}, OBSERVED)
            derived = feeds.render_no_school(school, feeds.no_school_events(years), {}, OBSERVED)
            reversed_years = {y: list(reversed(events)) for y, events in reversed(years.items())}
            self.assertEqual(derived, feeds.render_no_school(school, feeds.no_school_events(reversed_years),
                                                             {}, OBSERVED))
            self.assertEqual(terms, feeds.render(school, reversed_years, {}, OBSERVED))
            starts = [v["DTSTART;VALUE=DATE"] for v in events_by_uid(derived).values()]
            self.assertEqual(sorted(starts), starts)

    def test_unadvertised_year_and_overlapping_august_coverage(self):
        first_year = [feeds.Event("m6-term", "Module 6", date(2026, 9, 1), date(2027, 8, 30))]
        following = [feeds.Event("m1-term", "Module 1", date(2027, 8, 28), date(2028, 7, 21))]
        periods = feeds.no_school_periods({2026: first_year, 2027: following})
        self.assertEqual([(date(2028, 7, 22), date(2028, 8, 31))], [(e.start, e.last) for e in periods])

        later = [feeds.Event("m1-term", "Module 1", date(2028, 9, 1), date(2029, 7, 20)),
                 feeds.day_event("m1-inset", "INSET Day", date(2028, 8, 28))]
        periods = feeds.no_school_periods({2026: first_year, 2028: later})
        self.assertEqual([(date(2027, 8, 31), date(2027, 8, 31)),
                          (date(2028, 8, 28), date(2028, 8, 31)),
                          (date(2029, 7, 21), date(2029, 8, 31))], [(e.start, e.last) for e in periods])

    def test_corrected_break_reuses_uid_and_revises_only_that_block(self):
        html = read_capture("bgs")
        periods = feeds.no_school_events(feeds.parse("bgs", html))
        original = feeds.render_no_school("bgs", periods, {}, OBSERVED)
        old = feeds.previous_revisions("bgs", original)
        tomorrow = OBSERVED + timedelta(days=1)
        self.assertEqual(original, feeds.render_no_school("bgs", periods, old, tomorrow))
        html = html.replace("Thursday 22nd October 2026)", "Wednesday 21st October 2026)")
        revised = feeds.no_school_events(feeds.parse("bgs", html))
        before = events_by_uid(original)
        after = events_by_uid(feeds.render_no_school("bgs", revised, old, tomorrow))
        uid = next(k for k, v in before.items() if v["DTSTART;VALUE=DATE"] == "20261023")
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual([uid], [k for k in before if before[k] != after[k]])
        self.assertEqual(("20261022", "20261103", "1", "20270101T150737Z"),
                         tuple(after[uid][field] for field in
                               ("DTSTART;VALUE=DATE", "DTEND;VALUE=DATE", "SEQUENCE", "DTSTAMP")))

    def test_split_and_merge_keep_the_surviving_block_uid(self):
        def block(first, last):
            return feeds.Event("no-school", "No school", date.fromisoformat(first), date.fromisoformat(last))

        entire = [block("2026-12-19", "2027-01-04")]
        first = feeds.render_no_school("lsa", (entire, []), {}, OBSERVED)
        first_uid, = events_by_uid(first)
        split = [block("2026-12-19", "2026-12-31"), block("2027-01-02", "2027-01-04")]
        second = feeds.render_no_school("lsa", (split, []), feeds.previous_revisions("lsa", first), OBSERVED + feeds.DAY)
        self.assertEqual("20270101", events_by_uid(second)[first_uid]["DTEND;VALUE=DATE"])
        self.assertEqual(2, len(events_by_uid(second)))
        third = feeds.render_no_school("lsa", (entire, []), feeds.previous_revisions("lsa", second), OBSERVED + 2 * feeds.DAY)
        self.assertEqual([first_uid], list(events_by_uid(third)))
        self.assertEqual("2", events_by_uid(third)[first_uid]["SEQUENCE"])

    def test_generate_pair_once_and_keep_pair_if_second_file_fails(self):
        html = read_capture("bgs")
        changed = html.replace("Tuesday 8th September 2026", "Wednesday 9th September 2026")
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            with patch.object(feeds, "parse", wraps=feeds.parse) as parse:
                feeds.update("bgs", html, out, OBSERVED)
                parse.assert_called_once_with("bgs", html)
            original = {p.name: p.read_bytes() for p in out.iterdir()}
            self.assertEqual({"bgs.ics", "bgs-no-school.ics"}, set(original))
            with patch.object(feeds, "render_no_school", side_effect=ValueError("invalid derived feed")):
                with self.assertRaises(ValueError):
                    feeds.update("bgs", changed, out, OBSERVED)
            self.assertEqual(original, {p.name: p.read_bytes() for p in out.iterdir()})
            replace = Path.replace

            def fail_second(path, target):
                if target.name == "bgs-no-school.ics":
                    raise OSError("cannot replace second file")
                return replace(path, target)

            with patch.object(Path, "replace", fail_second), self.assertRaises(OSError):
                feeds.update("bgs", changed, out, OBSERVED)
            self.assertEqual(original, {p.name: p.read_bytes() for p in out.iterdir()})

    def test_unchanged_file_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            html = read_capture("lsa")
            feeds.update("lsa", html, out, OBSERVED)
            with patch.object(Path, "replace", side_effect=AssertionError("unexpected write")):
                feeds.update("lsa", html, out, OBSERVED + timedelta(days=1))


if __name__ == "__main__":
    unittest.main()
