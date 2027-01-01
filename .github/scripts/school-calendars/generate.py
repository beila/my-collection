"""Generate the public school calendars. Requires Python 3.10 or later."""

import argparse
import calendar
import errno
import os
import re
import signal
import socket
import ssl
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException, IncompleteRead
from itertools import chain, count
from pathlib import Path
from threading import current_thread, main_thread
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

SOURCES = {
    "lsa": "https://leighstationersacademy.org.uk/academy-life/term-dates/",
    "bgs": "https://www.bexleygs.co.uk/page/?title=Term+Dates&pid=329",
}
NAMES = {"lsa": "Leigh Stationers' Academy", "bgs": "Bexley Grammar School"}
RETRY_DELAYS = (20, 60, 120)
FETCH_BUDGET = 330
REQUEST_TIMEOUT = 25
LSA_LAST_SUMMER = 2027
BGS_LAST_SUMMER = 2030
DAY = timedelta(days=1)
TERMS = [f"{season} Term {n}" for season in ("Autumn", "Spring", "Summer") for n in (1, 2)]
LSA_BREAKS = ["Autumn Break", "Christmas Break", "Winter Break", "Easter Break", "Spring Break"]
BGS_BREAKS = ["Half Term", "Christmas Holiday", "Half Term", "Easter Holiday", "Half Term"]
BANK_NAMES = {
    "Christmas Day", "Boxing Day", "New Year's Day", "Good Friday", "Easter Monday",
    "Early May bank holiday", "Spring bank holiday", "Summer bank holiday",
}
RANGE_SEP = r"\s*[-–—]\s*"
COHORT = r"(?:all year groups|years? \d{1,2}(?:(?:, | and )(?:year )?\d{1,2})*)"


def require(condition, message):
    if not condition:
        raise ValueError(message)


class MainContent(HTMLParser):
    """Read the main element. The LSA break cells have an unclosed p before a style."""

    void = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, html):
        super().__init__()
        self.root = ET.Element("document")
        self.stack = [self.root]
        self.complete = False
        self.feed(html)
        self.close()
        require(self.complete and len(self.root) == 1, "missing or incomplete main element")

    def handle_starttag(self, tag, attrs):
        if len(self.stack) == 1 and tag != "main":
            return
        elem = ET.SubElement(self.stack[-1], tag, dict(attrs))
        if tag not in self.void:
            self.stack.append(elem)
        elif tag == "br":
            elem.text = " "

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                if tag == "main":
                    self.complete = True
                break

    def handle_data(self, data):
        if len(self.stack) == 1 or self.stack[-1].tag in ("style", "script"):
            return
        elem = self.stack[-1]
        if len(elem):
            elem[-1].tail = (elem[-1].tail or "") + data
        else:
            elem.text = (elem.text or "") + data


def content(elem):
    return " ".join("".join(elem.itertext()).split())


def by_class(root, tag, name):
    return [el for el in root.iter(tag) if name in el.get("class", "").split()]


def check_coverage(container, elements):
    # Detect a new date row outside the expected elements.
    actual = "".join(content(container).split())
    parsed = "".join("".join(content(el).split()) for el in elements)
    require(actual == parsed, "unrecognised text inside the term dates section")


def one(items, name):
    require(len(items) == 1, f"expected one {name}, found {len(items)}")
    return items[0]


def school_year(label):
    match = re.fullmatch(r"(20\d\d)\s*[-–/]\s*(20\d\d|\d\d)", label)
    require(match, f"invalid academic year {label!r}")
    year = int(match[1])
    require(match[2] in (str(year + 1), str(year + 1)[2:]), f"invalid year span {label}")
    return year


def british_date(value, year, early_august=False):
    match = re.fullmatch(r"([A-Za-z]+) (\d{1,2})(st|nd|rd|th)? ([A-Za-z]+)(?: (20\d\d))?", value)
    require(match, f"unrecognised British date {value!r}")
    weekday, day, suffix, month, explicit_year = match.groups()
    month = list(calendar.month_name).index(month)
    day = int(day)
    ordinal = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    require(suffix in (None, ordinal), f"invalid ordinal {value}")
    first_year = month >= 9 or (month == 8 and early_august)
    actual_year = year if first_year else year + 1
    require(not explicit_year or int(explicit_year) == actual_year, f"wrong academic year in {value}")
    result = date(actual_year, month, day)
    require(calendar.day_name[result.weekday()] == weekday, f"weekday disagrees with {result}: {value}")
    return result


def span(value, year):
    parts = re.split(RANGE_SEP, value)
    require(len(parts) == 2, f"expected a date range in {value!r}")
    start, last = (british_date(part, year) for part in parts)
    require(start <= last, f"backwards range {value}")
    return start, last


def fragment_token(text):
    return quote(text, safe="").replace("-", "%2D")


@dataclass(frozen=True, order=True)
class SourceText:
    school: str
    text: str
    prefix: str = ""
    year_label: str = ""

    def directive(self):
        context = fragment_token(self.prefix) + "-," if self.prefix else ""
        return "text=" + context + fragment_token(self.text)


def source_link(refs):
    directives = [ref.directive() for ref in refs]
    # The year heading stays visible when the site hides the table.
    directives.extend("text=" + fragment_token(ref.year_label) for ref in refs if ref.year_label)
    return SOURCES[refs[0].school] + "#:~:" + "&".join(dict.fromkeys(directives))


def source_references(school, root, tags):
    blocks = [(el, content(el)) for el in root.iter() if el.tag in tags]
    blocks = [(el, value) for el, value in blocks if value]
    texts = [value.casefold() for _, value in blocks]
    refs = {}
    for i, (el, value) in enumerate(blocks):
        # A date can also appear inside a term heading. Use the preceding block to select the correct row.
        repeated = any(texts[i] in other for j, other in enumerate(texts) if j != i)
        prefix = blocks[i - 1][1] if repeated and i else ""
        refs[el] = SourceText(school, value, prefix)
    return refs


@dataclass(frozen=True)
class Event:
    slot: str
    title: str
    start: date
    last: date
    description: str = ""
    refs: tuple[SourceText, ...] = ()
    cohort_day_off: bool = False


def day_event(slot, title, start, refs=()):
    return Event(slot, title, start, start, refs=refs)


def attendance(value, note, year, slot, early_august=False):
    date_value = british_date(value, year, early_august)
    audience = "all" if "all year" in note.lower() else "group"
    return day_event(f"{slot}-return-{audience}", note, date_value)


def validate_terms(events):
    terms = sorted((e for e in events if e.slot.endswith("-term")), key=lambda e: e.slot)
    require(len(terms) == 6, "expected six academic periods")
    require(all(e.start <= e.last for e in terms), "term finishes before its start")
    require(all(a.last < b.start for a, b in zip(terms, terms[1:])), "invalid term order")
    for i, term in enumerate(terms):
        prefix = term.slot.removesuffix("term")
        for e in (e for e in events if e.slot.startswith(prefix + "return-")):
            require(term.start <= e.start <= term.last, f"return outside {term.title}")
        if i < 5:
            holiday = one([e for e in events if e.slot == prefix + "break"], term.title + " break")
            require(term.last < holiday.start <= holiday.last <= terms[i + 1].start,
                    f"break dates disagree with {term.title}")


def lsa_module(year, number, cells):
    prefix = f"m{number}"
    starts, finishes, events = [], [], []
    require(len(cells) % 2 == 0, f"unpaired label in Module {number}")
    for labels, values in zip(cells[::2], cells[1::2]):
        label = one(labels, "LSA label").text
        if label == "Start":
            require(not starts, f"duplicate start in Module {number}")
            for ref in values:
                value = ref.text
                parts = re.fullmatch(r"(.+?) \((Return for " + COHORT + r")\)", value, re.I)
                if parts:
                    event = attendance(parts[1], parts[2], year, prefix, number == 1)
                    events.append(event)
                    starts.append((event.start, ref))
                else:
                    require(len(values) == 1, "unlabelled staggered start")
                    starts.append((british_date(value, year, number == 1), ref))
        elif label == "Finish":
            ref = one(values, label)
            finishes.append((british_date(ref.text, year), ref))
        elif label in ("INSET Day", "Bank Holiday"):
            key = "inset" if label == "INSET Day" else "bank"
            for ref in values:
                events.append(day_event(f"{prefix}-{key}", label, british_date(ref.text, year, number == 1), (ref,)))
        elif number <= 5 and label == LSA_BREAKS[number - 1]:
            ref = one(values, label)
            events.append(Event(prefix + "-break", label, *span(ref.text, year), refs=(ref,)))
        else:
            raise ValueError(f"unknown Module {number} label {label!r}")
    require(starts, f"missing Module {number} start")
    start, start_ref = min(starts)
    last, end_ref = one(finishes, "finish")
    events.append(Event(prefix + "-term", f"Module {number}", start, last, refs=(start_ref, end_ref)))
    return events


def parse_lsa(root):
    groups = [el for el in by_class(root, "div", "tabbed-content")
              if any(re.search(r"20\d\d", content(a)) for a in el.findall(".//a[@role='tab']"))]
    group = one(groups, "academic year tab list")
    refs = source_references("lsa", group, {"p", "h2"})
    panel_list = group.findall(".//div[@role='tabpanel']")
    panels = {p.get("id"): p for p in panel_list}
    require(len(panels) == len(panel_list), "duplicate LSA panel ID")
    years = {}
    for tab in group.findall(".//a[@role='tab']"):
        year_label = content(tab)
        year = school_year(year_label)
        target = tab.get("href", "").removeprefix("#")
        require(year not in years and target in panels, f"duplicate or missing year panel {year}")
        panel = panels.pop(target)
        modules = {}
        number = None
        cells = by_class(panel, "div", "col-inner")
        check_coverage(panel, cells)
        for cell in cells:
            headings = cell.findall(".//h2")
            if headings:
                check_coverage(cell, headings)
                heading = content(one(headings, "module heading"))
                match = re.fullmatch(r"Module ([1-6])", heading)
                require(match and not cell.findall(".//p"), f"unknown module heading {heading!r}")
                number = int(match[1])
                require(number not in modules, f"duplicate Module {number}")
                modules[number] = []
            else:
                paragraphs = list(cell.iter("p"))
                check_coverage(cell, paragraphs)
                values = [replace(refs[p], year_label=year_label) for p in paragraphs if p in refs]
                require(number and values, f"empty or misplaced cell in {year}")
                modules[number].append(values)
        require(set(modules) == set(range(1, 7)), f"incomplete LSA modules for {year}")
        events = [e for n, cells in modules.items() for e in lsa_module(year, n, cells)]
        require(all(any(e.slot.endswith(suffix) for e in events) for suffix in ("-bank", "-inset")),
                f"missing bank holidays or INSET days in {year}")
        years[year] = events
    require(not panels, "unadvertised LSA academic year panel")
    return years


def bgs_table(table, year, refs, year_label):
    events, headings, banks = [], [], set()
    section = ""
    rows = list(table.iter("tr"))
    check_coverage(table, rows)
    for row in rows:
        cells = [cell for cell in row if cell.tag in ("th", "td") and content(cell)]
        check_coverage(row, cells)
        if not cells:
            continue
        cell = one(cells, "populated BGS cell per row")
        ref = replace(refs[cell], year_label=year_label)
        value = ref.text
        if cell.tag == "th":
            term = re.fullmatch(r"((?:Autumn|Spring|Summer) Term [12]) \((.+)\)", value)
            section = term[1] if term else value
            headings.append(section)
            if term:
                n = TERMS.index(section) + 1
                events.append(Event(f"t{n}-term", section, *span(term[2], year), refs=(ref,)))
        elif section == "INSET days (students not in school)":
            events.append(day_event("inset", "INSET day (students not in school)", british_date(value, year), (ref,)))
        elif section == "Public bank holidays":
            parts = re.split(RANGE_SEP, value, maxsplit=1)
            require(len(parts) == 2, f"unlabelled bank holiday {value!r}")
            base = parts[1].removesuffix(" (substitute day)")
            require(base not in banks, f"duplicate bank holiday {base}")
            banks.add(base)
            key = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
            events.append(day_event("bank-" + key, "Bank holiday – " + parts[1], british_date(parts[0], year), (ref,)))
        elif section in TERMS:
            n = TERMS.index(section) + 1
            note = re.fullmatch(r"(.+?)\s*[-–—]\s*(" + COHORT + r" (?:only )?in school)", value, re.I)
            if note:
                event = attendance(note[1], note[2], year, f"t{n}")
                cohort_day_off = (event.title.casefold().endswith(" only in school")
                                  and set(re.findall(r"\d+", event.title)) == {"7", "12"})
                events.append(replace(event, refs=(ref,), cohort_day_off=cohort_day_off))
            else:
                holiday = re.fullmatch(r"(Half Term|Christmas Holiday|Easter Holiday) (.+) inclusive", value)
                require(holiday and n <= 5 and holiday[1] == BGS_BREAKS[n - 1], f"unknown {section} row {value!r}")
                title = section.split()[0] + " half-term" if holiday[1] == "Half Term" else holiday[1]
                events.append(Event(f"t{n}-break", title, *span(holiday[2], year), refs=(ref,)))
        else:
            raise ValueError(f"unrecognised BGS section {section!r}")
    require(headings == TERMS + ["INSET days (students not in school)", "Public bank holidays"],
            f"missing, duplicate or unexpected BGS headings in {year}")
    require(BANK_NAMES <= banks, f"incomplete bank holiday table in {year}")
    for slot in ("inset", "t1-return-group", "t1-return-all"):
        require(any(e.slot == slot for e in events), f"missing {slot} in {year}")
    return events


def parse_bgs(root):
    region = one(by_class(root, "div", "content__region"), "term dates content")
    refs = source_references("bgs", region, {"h2", "th", "td"})
    years = {}
    tables = region.findall(".//table")
    for accordion in by_class(region, "div", "template--accordion"):
        heading = one(accordion.findall(".//h2"), "BGS year heading")
        year_label = content(heading)
        year = school_year(year_label)
        require(year not in years, f"duplicate BGS year {year}")
        table = one(accordion.findall(".//table"), f"term dates table for {year}")
        check_coverage(accordion, [heading, table])
        tables.remove(table)
        years[year] = bgs_table(table, year, refs, year_label)
    require(not tables, "term dates table outside a year accordion")
    return years


def parse(school, html):
    root = MainContent(html).root
    years = (parse_lsa if school == "lsa" else parse_bgs)(root)
    require(years, "no academic years found")
    for events in years.values():
        validate_terms(events)
        identities = {(e.slot, e.start) for e in events}
        require(len(identities) == len(events), "duplicate dated event")
    return years


def days_inclusive(first, last):
    return (first + DAY * offset for offset in range((last - first).days + 1))


def no_school_periods(years):
    coverage = set()
    in_term, closures = set(), set()
    for year, events in years.items():
        first = min(date(year, 9, 1), min(e.start for e in events))
        coverage.update(days_inclusive(first, date(year + 1, 8, 31)))
        for e in events:
            if e.slot.endswith("-term"):
                in_term.update(days_inclusive(e.start, e.last))
            elif e.cohort_day_off or {"inset", "bank"}.intersection(e.slot.split("-")):
                closures.update(days_inclusive(e.start, e.last))

    # Combine advertised years before subtraction. Two years can cover the same dates in August.
    days = sorted((coverage - in_term) | closures)
    require(days, "no off dates in validated school years")
    periods = []
    first = last = days[0]
    for day in days[1:]:
        if day != last + DAY:
            periods.append(Event("no-school", "No school", first, last))
            first = day
        last = day
    periods.append(Event("no-school", "No school", first, last))
    return periods


def with_closure_reasons(closure, source_events, *, cohort_range=None):
    ordinary = closure.slot == "no-school"
    reasons = []
    for event in source_events:
        first, last = cohort_range if event.cohort_day_off and cohort_range else (closure.start, closure.last)
        if event.last < first or event.start > last:
            continue
        if ordinary and event.slot.endswith("-break"):
            order, name = 0, event.title
        elif "inset" in event.slot.split("-"):
            order, name = 1, "INSET day"
        elif "bank" in event.slot.split("-"):
            name = event.title.removeprefix("Bank holiday – ").replace(" (substitute day)", " (substitute)")
            order, name = 2, "Bank holiday" if name.casefold() == "bank holiday" else name
        elif event.cohort_day_off:
            order, name = 3, event.title
        else:
            continue
        reasons.append((order, max(first, event.start), name, min(last, event.last), event.refs))

    occurrences = [(name, first, last, refs)
                   for _, first, name, last, refs in sorted(reasons)]
    if ordinary and not occurrences:
        weekend = all(day.weekday() >= 5 for day in days_inclusive(closure.start, closure.last))
        terms = sorted((e for e in source_events if e.slot.endswith("-term")), key=lambda e: e.start)
        bounds = []
        for term in terms:
            if term.last + DAY == closure.start:
                bounds.extend(term.refs[-1:])
            if term.start - DAY == closure.last:
                bounds.extend(term.refs[:1])
        occurrences.append(("Weekend" if weekend else "Between terms", closure.start, closure.last, bounds))
    labels = dict.fromkeys(name for name, _, _, _ in occurrences)
    title = closure.title + " · " + " + ".join(labels) if labels else closure.title
    if not ordinary:
        occurrences.insert(0, (closure.title, closure.start, closure.last, closure.refs))
    by_date = defaultdict(list)
    for name, first, last, refs in occurrences:
        by_date[name, first, last].extend(refs)
    lines = []
    for (name, first, last), refs in by_date.items():
        dates = str(first) if first == last else f"{first} to {last} (inclusive)"
        lines.append(f"{name} — {dates}")
        if refs:
            lines.append(source_link(refs))
    return replace(closure, title=title, description="\n".join(lines))


def no_school_events(years, through_summer_start=None, *, through_summer_end=None):
    last_marker = (through_summer_start, "summer-start") if through_summer_start is not None else None
    if through_summer_end is not None:
        eligible = {year: events for year, events in years.items() if year < through_summer_end}
        require(eligible, f"no advertised academic year ending by summer {through_summer_end}")
        # The following year can confirm the last summer end only when the final term is available.
        if through_summer_end - 1 in eligible and through_summer_end in years:
            eligible[through_summer_end] = years[through_summer_end]
            last_marker = (through_summer_end, "summer-end")
        years = eligible
    periods = no_school_periods(years)
    source_events = list(chain.from_iterable(years.values()))
    summers, markers = set(), []
    for year, events in sorted(years.items()):
        final = one([e for e in events if e.slot in ("m6-term", "t6-term")], "final term")
        summer_year = year + 1
        through = date(summer_year, 8, 31)
        if summer_year in years:
            opening = one([e for e in years[summer_year] if e.slot in ("m1-term", "t1-term")], "first term")
            if opening.start <= final.last:
                continue
            through = opening.start - DAY

        # Find the merged closure spanning the term gap, including exceptions inside either term.
        block = next((p for p in periods if p.start <= final.last + DAY and p.last >= through), None)
        if block is not None:
            summers.add(block)
            start = day_event("summer-start", "Summer holiday starts", block.start, final.refs[-1:])
            start = with_closure_reasons(start, source_events, cohort_range=(block.start, final.last))
            markers.append((summer_year, start))
            if summer_year in years:
                end = day_event("summer-end", "Summer holiday ends", block.last, opening.refs[:1])
                end = with_closure_reasons(end, source_events, cohort_range=(opening.start, block.last))
                markers.append((summer_year, end))
    periods = [period for period in periods if period not in summers]
    if last_marker is not None:
        last = one([marker.start for year, marker in markers if (year, marker.slot) == last_marker],
                   f"{last_marker[0]} {last_marker[1]} marker")
        periods = [period for period in periods if period.last <= last]
        markers = [(year, marker) for year, marker in markers if marker.start <= last]
    return [with_closure_reasons(period, source_events) for period in periods], markers


def ical_text(text):
    return (text.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;"))


def fold(line):
    parts, current = [], bytearray()
    for char in line:
        encoded = char.encode("utf-8")
        if len(current) + len(encoded) > 75:
            parts.append(bytes(current))
            current = bytearray(b" ")
        current.extend(encoded)
    return b"\r\n".join([*parts, bytes(current)])


@dataclass
class Revision:
    start: str
    end: str
    summary: str
    stamp: str
    sequence: int
    description: str = ""


def previous_revisions(school, data):
    previous = defaultdict(dict)
    unfolded = re.sub(r"\r?\n[ \t]", "", data.decode("utf-8")).splitlines()
    require(unfolded and unfolded[0] == "BEGIN:VCALENDAR" and unfolded[-1] == "END:VCALENDAR",
            "invalid calendar on disk")
    fields = None
    for line in unfolded:
        if line == "BEGIN:VEVENT":
            require(fields is None, "invalid nested event on disk")
            fields = {}
        elif line == "END:VEVENT":
            require(fields is not None, "incomplete event on disk")
            uid = re.fullmatch(school + r"-(20\d\d)-([a-z0-9-]+)\.(\d+)@beila\.github\.io", fields["UID"])
            require(uid, "unrecognised event UID on disk")
            group = previous[(int(uid[1]), uid[2])]
            index = int(uid[3])
            require(index not in group, f"duplicate UID {uid[0]}")
            group[index] = Revision(fields["DTSTART;VALUE=DATE"], fields["DTEND;VALUE=DATE"],
                                    fields["SUMMARY"], fields["DTSTAMP"], int(fields["SEQUENCE"]),
                                    fields.get("DESCRIPTION", ""))
            fields = None
        elif fields is not None:
            key, value = line.split(":", 1)
            fields[key] = value
    require(previous and fields is None, "empty or incomplete calendar on disk")
    return previous


def revisions(old, events, stamp, prefix):
    # Match unchanged dates first. An extra INSET day must not renumber later INSET days.
    old_by_date = {rev.start: index for index, rev in old.items()}
    pending = {}
    for event in sorted(events, key=lambda e: e.start):
        start = event.start.strftime("%Y%m%d")
        pending[start] = Revision(start, (event.last + DAY).strftime("%Y%m%d"),
                                  ical_text(f"{prefix} {event.title}"), stamp, 0, ical_text(event.description))
    matching = {start: old_by_date[start] for start in pending if start in old_by_date}
    spare = sorted(set(old) - set(matching.values()), key=lambda index: old[index].start)
    if events and events[0].slot == "no-school":
        # A correction can move the start of a break. Keep its UID when the intervals still overlap.
        for start, rev in pending.items():
            if start in matching:
                continue
            index = next((i for i in spare if old[i].start < rev.end and start < old[i].end), None)
            if index is not None:
                matching[start] = index
                spare.remove(index)
        # A separate closure gets its own UID, even if a previous closure disappeared.
        new_dates = [int(s) for s in pending if s not in matching]
        extra = count(max([0, *old, *new_dates]) + 1)
        numbers = (n if n not in old else next(extra) for n in new_dates)
    else:
        numbers = chain(spare, count(max(old, default=0) + 1))
    for start, rev in pending.items():
        index = matching[start] if start in matching else next(numbers)
        prior = old.get(index)
        if prior:
            changed = ((rev.start, rev.end, rev.summary, rev.description) !=
                       (prior.start, prior.end, prior.summary, prior.description))
            rev.sequence = prior.sequence + int(changed)
            rev.stamp = max(stamp, prior.stamp) if changed else prior.stamp
        yield index, rev


def render(school, years, previous, now):
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    groups = defaultdict(list)
    for year, events in years.items():
        for event in events:
            groups[year, event.slot].append(event)
    for year in {year for year, _ in previous}:
        if year < min(years) and now.date() >= date(year + 1, 9, 1):
            continue
        require(year in years, f"previously published academic year {year} missing")
    entries = []
    for (year, slot), events in groups.items():
        for index, rev in revisions(previous.get((year, slot), {}), events, stamp, school.upper()):
            entries.append((rev.start, f"{school}-{year}-{slot}.{index}@beila.github.io", rev))
    return calendar_bytes(school, "term dates", entries)


def render_no_school(school, events, previous, now):
    periods, markers = events
    old, birth_years = {}, {}
    for (year, slot), group in previous.items():
        if slot in ("summer-start", "summer-end"):
            continue
        require(slot == "no-school" and old.keys().isdisjoint(group), "invalid no-school UID on disk")
        old.update(group)
        birth_years.update(dict.fromkeys(group, year))
    entries = []
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    for index, rev in revisions(old, periods, stamp, school.upper()):
        year = birth_years.get(index, rev.start[:4])
        entries.append((rev.start, f"{school}-{year}-no-school.{index}@beila.github.io", rev))
    for year, marker in markers:
        group = previous.get((year, marker.slot), {})
        for index, rev in revisions(group, [marker], stamp, school.upper()):
            entries.append((rev.start, f"{school}-{year}-{marker.slot}.{index}@beila.github.io", rev))
    return calendar_bytes(school, "no school", entries)


def calendar_bytes(school, label, entries):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//beila//School Term Dates//EN",
             "CALSCALE:GREGORIAN", f"X-WR-CALNAME:{ical_text(NAMES[school])} {label}"]
    for _, uid, rev in sorted(entries):
        lines.extend(["BEGIN:VEVENT", "UID:" + uid, "DTSTAMP:" + rev.stamp, f"SEQUENCE:{rev.sequence}",
                      "DTSTART;VALUE=DATE:" + rev.start, "DTEND;VALUE=DATE:" + rev.end,
                      "SUMMARY:" + rev.summary])
        if rev.description:
            lines.append("DESCRIPTION:" + rev.description)
        lines.extend(["TRANSP:TRANSPARENT", "URL:" + SOURCES[school], "END:VEVENT"])
    lines.append("END:VCALENDAR")
    return b"\r\n".join(fold(line) for line in lines) + b"\r\n"


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RequestDeadlineExpired(Exception):
    pass


@contextmanager
def request_deadline(seconds):
    # The socket timeout applies to each operation. Limit the entire request on the workflow runner.
    if (not hasattr(signal, "setitimer") or current_thread() is not main_thread()
            or signal.getitimer(signal.ITIMER_REAL)[0]):
        yield
        return

    def expire(signum, frame):
        raise RequestDeadlineExpired

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    except RequestDeadlineExpired:
        raise TimeoutError("timed out") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def read_page(school, response):
    require(response.status == 200 and response.headers.get_content_type() == "text/html",
            f"unexpected HTTP response for {school}")
    limit = 2 * 1024 * 1024
    length = response.length
    require(length is None or length <= limit, "unexpectedly large school page")
    data = response.read(limit + 1)
    require(len(data) <= limit, "unexpectedly large school page")
    if length is not None and len(data) < length:
        raise IncompleteRead(data, length - len(data))
    return data.decode(response.headers.get_content_charset() or "utf-8")


def retry_reason(school, exc):
    if isinstance(exc, HTTPError):
        if exc.code in (408, 429, 500, 502, 503, 504) or (school == "lsa" and exc.code == 403):
            return f"HTTP {exc.code}"
        return None
    reason = exc.reason if isinstance(exc, URLError) else exc
    if isinstance(reason, (TimeoutError, ConnectionError, IncompleteRead, ssl.SSLEOFError)):
        return type(reason).__name__
    if isinstance(reason, socket.gaierror):
        return "gaierror" if reason.errno == socket.EAI_AGAIN else None
    if isinstance(reason, OSError) and reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
        return "OSError"
    return None


def retry_after(value):
    value = value.strip()
    if not value:
        return 0
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp() - time.time()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def fetch(school):
    deadline = time.monotonic() + FETCH_BUDGET
    request = Request(SOURCES[school], headers={"User-Agent": "my-collection-school-term-dates/1.0"})
    opener = build_opener(NoRedirects)
    timeout = REQUEST_TIMEOUT
    for delay in (*RETRY_DELAYS, None):
        try:
            with request_deadline(timeout), opener.open(request, timeout=timeout) as response:
                return read_page(school, response)
        except (OSError, IncompleteRead) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            reason = retry_reason(school, exc)
            if reason is None or delay is None:
                raise
            if isinstance(exc, HTTPError) and exc.headers:
                delay = max(delay, retry_after(exc.headers.get("Retry-After", "")))
            if delay >= deadline - time.monotonic():
                raise
            print(f"{school.upper()} {reason}, retrying in {delay:g}s", file=sys.stderr)
            time.sleep(delay)
            timeout = min(REQUEST_TIMEOUT, deadline - time.monotonic())
            if timeout <= 0:
                raise


def replace_calendars(output_dir, changes):
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as directory:
        scratch = Path(directory)
        for target, (data, original) in changes.items():
            path = scratch / target.name
            path.write_bytes(data)
            path.chmod(0o644)
            if original is not None:
                path.with_suffix(".bak").write_bytes(original)
        installed = []
        try:
            for target in changes:
                (scratch / target.name).replace(target)
                installed.append(target)
        except OSError:
            for target in installed:
                backup = (scratch / target.name).with_suffix(".bak")
                if backup.exists():
                    backup.replace(target)
                else:
                    target.unlink()
            raise


def update(school, html, output_dir, now):
    years = parse(school, html)
    outputs = [(school, years, render)]
    derived = school + "-no-school"
    last_summer = LSA_LAST_SUMMER if school == "lsa" else BGS_LAST_SUMMER
    retired = (min(years) >= last_summer
               and now.date() >= date(last_summer, 9, 1)
               and (output_dir / f"{derived}.ics").is_file())
    if not retired:
        if school == "lsa":
            periods, markers = no_school_events(years, through_summer_start=last_summer)
        else:
            periods, markers = no_school_events(years, through_summer_end=last_summer)
        outputs.append((derived, (periods, markers), render_no_school))
    changes = {}
    for name, rows, build in outputs:
        target = output_dir / f"{name}.ics"
        original = target.read_bytes() if target.exists() else None
        previous = previous_revisions(school, original) if original is not None else {}
        data = build(school, rows, previous, now)
        if data != original:
            changes[target] = (data, original)
    if changes:
        replace_calendars(output_dir, changes)
    for year, events in sorted(years.items()):
        print(f"{school.upper()} {year}–{year + 1}: {len(events)} events, "
              f"{min(e.start for e in events)} to {max(e.last for e in events)} (inclusive)")
    if retired:
        print(f"{output_dir / f'{derived}.ics'}: retained after the school retired the source year")
    else:
        print(f"{school.upper()}: {len(periods)} no-school blocks and {len(markers)} summer markers")
    for name, _, _ in outputs:
        target = output_dir / f"{name}.ics"
        print(f"{target}: {'updated' if target in changes else 'unchanged'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("school", choices=SOURCES)
    parser.add_argument("--html", type=Path, help="read a local source capture")
    parser.add_argument("--output-dir", type=Path, default=Path("school-term-dates"))
    args = parser.parse_args()
    try:
        html = args.html.read_text(encoding="utf-8") if args.html else fetch(args.school)
        epoch = os.environ.get("SOURCE_DATE_EPOCH")
        now = datetime.fromtimestamp(int(epoch), timezone.utc) if epoch else datetime.now(timezone.utc)
        update(args.school, html, args.output_dir, now)
    except (OSError, ValueError, LookupError, HTTPException) as exc:
        parser.exit(1, f"{args.school.upper()} refresh failed: {exc}\n")


if __name__ == "__main__":
    main()
