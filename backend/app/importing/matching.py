# Compares each line the parser read with what's already on the calendar, and
# marks it for the preview:
#   new      will be added;
#   already  the same date, start time, course, type and title (ignoring case and
#            accents) is on the calendar, or was on an earlier line of this import:
#            skipped. The start time tells apart two classes on the same day;
#   changed  the same event moved (a different date, time or place): shown as
#            old -> new, and saving updates it;
#   error    the line couldn't be read (from the parser), with how to fix it.
# Reads the database, never writes to it: the preview saves nothing.

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import fold
from ..models import Course, Event
from .parser import LineProblem, ParsedEvent

# How far apart a moved event can be: the matching only looks this far around the import's dates.
_SEARCH_DAYS = 366


@dataclass
class PreviewRow:
    line: int
    text: str
    status: str  # new, already, changed or error
    event: ParsedEvent | None = None
    problem: LineProblem | None = None
    event_id: int | None = None  # the calendar's event, for "already" and "changed"
    in_import: bool = False  # "already": on an earlier line of this same import
    new_course: bool = False  # the course code isn't on the calendar yet: saving adds it
    changes: list[dict] = field(default_factory=list)  # [{field, before, after}] for "changed"

    def to_json(self) -> dict:
        """The row as the page (and the preview's hash) sees it."""
        out = {
            "line": self.line,
            "text": self.text,
            "status": self.status,
            "event_id": self.event_id,
            "in_import": self.in_import,
            "new_course": self.new_course,
            "changes": self.changes,
        }
        if self.problem:
            out |= {"message": self.problem.message, "template": self.problem.template, "params": self.problem.params}
        if self.event:
            e = self.event
            out |= {
                "date": e.date.isoformat(),
                "start_time": _hh_mm(e.start_time),
                "end_time": _hh_mm(e.end_time),
                "type": e.type,
                "course": e.course,
                "title": e.title,
                "details": e.details,
                "location": e.location,
                "source_link": e.source_link,
                "series": e.series,
            }
        return out


def _hh_mm(value: dt.time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


def term_of(day: dt.date) -> tuple[int, int]:
    """The school term: winter (Jan-Apr), summer (May-Aug) or fall (Sep-Dec)."""
    return day.year, (day.month - 1) // 4


def _key(course: str | None, event_type: str, title: str) -> tuple:
    return course, event_type, fold(" ".join(title.split()))


def _titles_alike(one: str, other: str) -> bool:
    """One title holds the other, word for word: "TP 2" and "TP 2 (revised)". Not
    "Lab 1" and "Lab 10", and not when the extra words number it: "Quiz" and
    "Quiz 2" are two events."""
    short, long = sorted((re.findall(r"\w+", fold(title)) for title in (one, other)), key=len)
    if not short:
        return False
    for i in range(len(long) - len(short) + 1):
        if long[i : i + len(short)] == short:
            around = long[max(i - 1, 0) : i] + long[i + len(short) :][:1]
            if not any(word[0].isdigit() for word in around):
                return True
    return False


def _by_start(value: Event | ParsedEvent) -> tuple:
    """To sort one day's events by start time, all-day first."""
    return value.start_time is not None, value.start_time or dt.time.min


def _differences(old: Event, new: ParsedEvent) -> list[dict]:
    """What saving the line would change on the event: date, times, place, and the
    title when it's more than a matter of case or accents. A line without a place
    keeps the event's place, so a room typed by hand isn't wiped."""
    pairs = [
        ("date", old.date.isoformat(), new.date.isoformat()),
        ("start_time", _hh_mm(old.start_time), _hh_mm(new.start_time)),
        ("end_time", _hh_mm(old.end_time), _hh_mm(new.end_time)),
    ]
    if new.location is not None:
        pairs.append(("location", old.location, new.location))
    if fold(old.title) != fold(new.title):
        pairs.append(("title", old.title, new.title))
    return [{"field": name, "before": before, "after": after} for name, before, after in pairs if before != after]


def classify(db: Session, items: list[ParsedEvent | LineProblem]) -> list[PreviewRow]:
    """One preview row per item, in the same order."""
    rows: list[PreviewRow] = []
    for item in items:
        if isinstance(item, LineProblem):
            rows.append(PreviewRow(item.line, item.text, "error", problem=item))
        else:
            rows.append(PreviewRow(item.line, item.text, "new", event=item))
    pending = [r for r in rows if r.event]
    if not pending:
        return rows

    known_courses = set(db.scalars(select(Course.code)))
    for row in pending:
        row.new_course = row.event.course is not None and row.event.course not in known_courses

    first = min(r.event.date for r in pending) - dt.timedelta(days=_SEARCH_DAYS)
    last = max(r.event.date for r in pending) + dt.timedelta(days=_SEARCH_DAYS)
    existing = list(db.scalars(select(Event).where(Event.date >= first, Event.date <= last)).unique())
    claimed: set[int] = set()  # events already matched by a line: one line per event

    # 1. The same event twice in this import: the second is "already there". Another
    #    start time makes it another event (a class in the morning and again in the
    #    afternoon), except for a deadline: that's one thing, due once.
    seen: dict[tuple, set[dt.time | None]] = defaultdict(set)
    for row in pending:
        e = row.event
        starts = seen[(e.date, *_key(e.course, e.type, e.title))]
        if starts and (e.type == "deadline" or None in (e.start_time, *starts) or e.start_time in starts):
            row.status, row.in_import = "already", True
        starts.add(e.start_time)
    pending = [r for r in pending if r.status == "new"]

    # 2. Same date, course, type and title: already there, or changed if its time
    #    or place differ. Done for every line before step 3, so a line that matches
    #    an event exactly always gets it.
    lines_of: dict[tuple, list[PreviewRow]] = defaultdict(list)
    for row in pending:
        e = row.event
        lines_of[(e.date, *_key(e.course, e.type, e.title))].append(row)
    events_of: dict[tuple, list[Event]] = defaultdict(list)
    for old in existing:
        events_of[(old.date, *_key(old.course_code, old.type, old.title))].append(old)
    rest = []
    for key, lines in lines_of.items():
        there = events_of.get(key, [])
        moved = []
        for row in lines:  # first the lines whose start time is on the calendar too
            same = [old for old in there if old.start_time == row.event.start_time]
            if same:
                # Several (rare): the one with nothing to change, if there is one.
                old = min(same, key=lambda o: (len(_differences(o, row.event)), o.id))
                there.remove(old)
                _matched(row, old, claimed)
            else:
                moved.append(row)
        if not there:
            rest += moved
        elif len(there) == len(moved):  # as many of each: their times changed, first to first
            moved.sort(key=lambda r: _by_start(r.event))
            for row, old in zip(moved, sorted(there, key=_by_start), strict=True):
                _matched(row, old, claimed)
        # Otherwise nothing says which one moved: the lines stay new, never a guess.

    # 3. The same event on another date: the same course, type and title, with the
    #    same source link or in the same term. Only when exactly one event fits, and
    #    never for weekly series: there, "Cours" every week has the same title, and
    #    moving the wrong week would be a silent mistake.
    rest = sorted((r for r in rest if not r.event.series), key=lambda r: r.line)
    renamed = []
    for row in rest:
        e = row.event
        key = _key(e.course, e.type, e.title)
        named = [o for o in _free(existing, claimed) if _key(o.course_code, o.type, o.title) == key]
        candidates = [o for o in named if e.source_link and o.source_link == e.source_link]
        if len(candidates) != 1:
            candidates = [o for o in named if term_of(o.date) == term_of(e.date)]
        if len(candidates) == 1:
            _matched(row, candidates[0], claimed)
        elif e.source_link:
            renamed.append(row)

    # 4. The same source link with a title that changed a little. The link alone isn't
    #    enough: one Moodle page or one email often holds several events. After every
    #    line of step 3, so an event goes to the line with its own title first.
    for row in renamed:
        e = row.event
        candidates = [
            o
            for o in _free(existing, claimed)
            if o.source_link == e.source_link
            and o.course_code == e.course
            and o.type == e.type
            and _titles_alike(o.title, e.title)
        ]
        if len(candidates) == 1:
            _matched(row, candidates[0], claimed)
    return rows


def _free(existing: list[Event], claimed: set[int]) -> list[Event]:
    """The events a line on another date may still match."""
    return [o for o in existing if o.id not in claimed and o.series_id is None]


def _matched(row: PreviewRow, old: Event, claimed: set[int]) -> None:
    claimed.add(old.id)
    row.event_id = old.id
    row.changes = _differences(old, row.event)
    row.status = "changed" if row.changes else "already"


def counts(rows: list[PreviewRow]) -> dict[str, int]:
    out = {"new": 0, "already": 0, "changed": 0, "error": 0}
    for row in rows:
        out[row.status] += 1
    return out
