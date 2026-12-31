# My Collection

Public generated reading copies used by local automation. The
`facebook-instapaper/` tree contains only publicly accessible Facebook post
articles and copied media.

Ordinary pushes to `main` trigger a GitHub Pages deployment. The school
calendar refresh checks publication separately after its automated pushes.
Build and deployment use separate jobs. Each upload has a unique artifact
name; deployment retries reuse the successful build's artifact.

## School Term Calendars

Use your calendar's **Subscribe by URL** option with the feed you want.

| School | Term dates subscription | No school subscription | Official term dates |
| --- | --- | --- | --- |
| Leigh Stationers' Academy | <https://beila.github.io/my-collection/school-term-dates/lsa.ics> | <https://beila.github.io/my-collection/school-term-dates/lsa-no-school.ics> | [LSA term dates](https://leighstationersacademy.org.uk/academy-life/term-dates/) |
| Bexley Grammar School | <https://beila.github.io/my-collection/school-term-dates/bgs.ics> | <https://beila.github.io/my-collection/school-term-dates/bgs-no-school.ics> | [BGS term dates](https://www.bexleygs.co.uk/page/?title=Term+Dates&pid=329) |

Dates come from LSA's academic-year tabs and BGS's yearly tables. BGS also
advertises an RSS feed for page edits. LSA links to its general events feed.
LSA modules and BGS terms span the school's published first and last dates.
Staggered returns, breaks, INSET days and bank holidays appear separately.
The school may list several entries on one date. For example, BGS lists
2 November 2026 as half-term, the start of Autumn Term 2, and an INSET day
when students stay home. All events use local all-day dates and leave
calendar availability free. Each event links to the official source.

The **No school** feeds cover each advertised academic year from 1 September
through the following 31 August. An earlier August date published for that year
extends coverage back to that date. Gaps between advertised years stay empty.
Every date outside the inclusive module or term ranges counts as a day off,
including weekends. Within a term, only published INSET days and bank holidays
count. A staggered return still counts as a school day if a year group attends.
Consecutive days off form one event except during the summer holiday.
Each **No school** title lists the reasons that apply during its date range.
For example, **BGS No school · Autumn half-term + INSET day** includes the
INSET day at the end of the break. Named bank holidays use the school's
published names. An unlabelled gap is shown as **Weekend** if every day
falls on a weekend, or **Between terms** otherwise.

Open an event to see the exact dates for each reason. The description lists
each occurrence on its own line. For example, BGS lists “Autumn half-term —
2026-10-23 to 2026-11-02 (inclusive)” and “INSET day — 2026-11-02” for
the same closure. Each INSET day and bank holiday has its own date, even
when several share a name. The link below each date points to the school's
published wording. For a summer marker or an unlabelled gap, it points to
the term boundary used to calculate the date. The link also targets the
academic year heading. If the date is hidden, select the LSA year tab or
expand the BGS year accordion. Text highlighting depends on the browser.

Summer has one-day **Summer holiday starts** and **Summer holiday ends**
markers on the first and last days off. A marker also names any INSET day
or bank holiday on that exact date. INSET days and bank holidays can
extend the break into either term. For example, BGS summer 2027 starts on
21 July and ends on 1 September. The start can appear as soon as the school
publishes its final term. The end appears once the school publishes the
following academic year's first term.
The LSA no-school feed ends with its 2027 summer start marker.
It retains the published dates if LSA retires the 2026–27 source year.

The last BGS no-school year is 2029–30. Its summer 2030 start appears
when BGS publishes the final term. The 2030–31 first term can confirm the
end marker, including adjoining INSET days and bank holidays. That marker
closes the feed. Earlier years retire with their source tables. Once BGS
retires all eligible years, the last published no-school feed stays available.
The BGS term dates subscription continues to cover all advertised years.

**Refresh school term dates** runs daily at 05:17 UTC and supports manual
dispatch on `main`. Each school refreshes independently. One validated page
supplies both feeds for that school, and the workflow stages the pair together.
A malformed page or missing current or future academic year keeps that
school's last good pair and fails the run. A complete source can remove an
optional event.
A retired year can drop after 31 August if later years are available.
Corrected term dates keep their UIDs. Each summer marker keeps its UID
for that school and summer year when its date changes. Other no-school
blocks match previous blocks by start date, then by overlap. Unchanged
events keep their revision timestamps.

The refresh compares all four anonymous Pages downloads with `main` on every run.
If a fresh request already serves the right file, the refresh waits for the
subscription URL to catch up. If a file stays missing or stale while the
Pages queue is idle, it dispatches the existing `pages.yml` once and
verifies the subscription URLs again.
A network or permission error fails verification. A manual
rerun repeats the check. The refresh uses the repository's job-scoped
`GITHUB_TOKEN`. The update job needs permission to push the feeds to
`main`, and the verification job needs permission to dispatch workflows.

Run the offline parser tests from the repository root.

```sh
python3 -B -m unittest discover -s .github/scripts/school-calendars
```

To check a saved school page, pass `lsa` or `bgs` to
`.github/scripts/school-calendars/generate.py` with
`--html /path/to/capture.html --output-dir /path/to/output`. An empty output
directory starts a new calendar. Set `SOURCE_DATE_EPOCH` for reproducible
first-revision timestamps when comparing two clean builds.

## Image Retention

New converter images are served from Backblaze B2. Exact copies remain in
`image-originals/images/v1/`, deduplicated by content hash, while repository
capacity permits. The Pages staging script excludes this archive. Existing
image files remain in place; migration does not authorize their deletion.

## Neo Picker

`neo-picker/` is a full-screen static application for choosing one random item
from the current Instapaper Neo RSS window. The maintenance scheduler publishes
its credential-free `bookmarks.json`; the private RSS URL and account key are
never stored in this repository. The published bookmark titles, descriptions,
original URLs, and bookmark IDs are public.

The app opens original and Instapaper URLs in the current tab and restores the
selected preview after browser Back. Its Instapaper control is for manual
archive work and is not labelled as an archive operation. YouTube entries can
open confirmation flows that mark a channel for later routing to Neo or Brown
by the maintenance scheduler.

## Privacy Boundary

Facebook collector state and authenticated-only generated articles are stored
outside this public repository under
`instapaper-picker/private-facebook-content/`. The Pages staging script fails
if a Facebook state file appears here, preventing private collector metadata
from being deployed accidentally.
