import contextlib
import io
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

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
            if key in ("UID", "DTSTART;VALUE=DATE", "DTEND;VALUE=DATE", "SUMMARY", "SEQUENCE", "DTSTAMP"):
                event[key] = value
    return result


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
            with self.assertRaises(ValueError):
                feeds.update("lsa", "<main>Unavailable</main>", out, OBSERVED)
            html = read_capture("bgs").replace("Tuesday 8th September 2026", "Wednesday 9th September 2026")
            feeds.update("bgs", html, out, OBSERVED)
            self.assertEqual(old_lsa, (out / "lsa.ics").read_bytes())
            self.assertNotEqual(old_bgs, (out / "bgs.ics").read_bytes())

    def test_unchanged_file_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            out = Path(directory)
            html = read_capture("lsa")
            feeds.update("lsa", html, out, OBSERVED)
            with patch.object(Path, "replace", side_effect=AssertionError("unexpected write")):
                feeds.update("lsa", html, out, OBSERVED + timedelta(days=1))


if __name__ == "__main__":
    unittest.main()
