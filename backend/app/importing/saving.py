# Saving a preview as one import, and undoing an import. The router has already
# checked that these rows are exactly the ones shown in the preview.
#   save_import(): adds the "new" rows, updates the "changed" ones (keeping their
#     old values in import_changes), and records it all as one ImportRun.
#   undo_import(): removes what the import added (its events, and the courses it
#     made for them) and puts back what it changed. Refused (NewerImport) while a
#     newer import that changed the same event isn't undone.
# Neither commits: the router does, so a failure halfway leaves nothing behind.

import datetime as dt
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import fold
from ..models import Course, Event, ImportChange, ImportRun
from ..routers import courses
from .matching import PreviewRow

# The fields an import can change on an existing event, and so the ones undo puts back.
CHANGEABLE = ("date", "start_time", "end_time", "location", "title")


def _snapshot(item: Event) -> dict:
    """The changeable fields as JSON (dates and times as text)."""
    return {
        "date": item.date.isoformat(),
        "start_time": item.start_time.strftime("%H:%M") if item.start_time else None,
        "end_time": item.end_time.strftime("%H:%M") if item.end_time else None,
        "location": item.location,
        "title": item.title,
    }


def _restore(item: Event, before: dict) -> None:
    item.date = dt.date.fromisoformat(before["date"])
    item.start_time = dt.time.fromisoformat(before["start_time"]) if before["start_time"] else None
    item.end_time = dt.time.fromisoformat(before["end_time"]) if before["end_time"] else None
    item.location = before["location"]
    item.title = before["title"]


def save_import(
    db: Session,
    rows: list[PreviewRow],
    source: str,
    line_count: int,
    extra_fields: dict | None = None,
) -> ImportRun | None:
    """Saves the new and changed rows as one import. `extra_fields` are set on
    every new event (e.g. which calendar it goes in). Nothing to save: no import
    is recorded, and None comes back."""
    to_add = [r for r in rows if r.status == "new"]
    to_change = [r for r in rows if r.status == "changed"]
    if not to_add and not to_change:
        return None
    run = ImportRun(
        source=source,
        line_count=line_count,
        added=len(to_add),
        changed=len(to_change),
        skipped=sum(r.status == "already" for r in rows),
    )
    db.add(run)
    db.flush()  # Gives the import its id, for the events to point to.

    # One series per "weekly until" line. When some of its weeks are already on the
    # calendar as a series (the same class, now until later), the new weeks join it,
    # so that deleting the whole series takes them too.
    series_ids: dict[int, str] = {}
    for row in rows:
        if row.event and row.event.series and row.event_id is not None:
            if series_id := db.get(Event, row.event_id).series_id:
                series_ids[row.line] = series_id
    for row in to_add:
        e = row.event
        item = Event(
            title=e.title,
            type=e.type,
            course=courses.get_or_create(db, e.course),  # An unknown code makes the course now, not at preview.
            date=e.date,
            start_time=e.start_time,
            end_time=e.end_time,
            location=e.location,
            details=e.details,
            source_link=e.source_link,
            series_id=series_ids.setdefault(row.line, uuid.uuid4().hex) if e.series else None,
            import_id=run.id,
        )
        for name, value in (extra_fields or {}).items():
            setattr(item, name, value)
        db.add(item)

    for row in to_change:
        item = db.get(Event, row.event_id)
        db.add(ImportChange(import_id=run.id, event_id=item.id, before=_snapshot(item)))
        e = row.event
        item.date, item.start_time, item.end_time = e.date, e.start_time, e.end_time
        if e.location is not None:
            item.location = e.location
        if fold(item.title) != fold(e.title):  # like the preview: a change of case or accents isn't one
            item.title = e.title
    db.flush()
    return run


class NewerImport(Exception):
    """A newer import changed one of the same events: `run` is the one to undo first."""

    def __init__(self, run: ImportRun):
        self.run = run
        super().__init__(f"Import #{run.id} changed the same event since.")


def _changes(db: Session, run: ImportRun) -> list[tuple[ImportChange, Event]]:
    """What this import changed on the events still there, last change first. An event
    made after the import isn't the one it changed: it got the id of a deleted one
    (from before deleting an event also deleted its changes, see models.py)."""
    query = (
        select(ImportChange, Event)
        .join(Event, Event.id == ImportChange.event_id)
        .where(ImportChange.import_id == run.id, Event.created_at <= run.created_at)
        .order_by(ImportChange.id.desc())
    )
    return [(change, item) for change, item in db.execute(query).unique()]


def undo_import(db: Session, run: ImportRun) -> tuple[int, int]:
    """(removed, restored). A changed event goes back to how it was just before
    this import, even if it was edited by hand since: undo means "as before".
    Raises NewerImport, before touching anything, when a newer import changed the
    same event: its own undo would later bring back what this one had set."""
    changes = _changes(db, run)
    newer = db.scalar(
        select(ImportRun)
        .join(ImportChange, ImportChange.import_id == ImportRun.id)
        .where(
            ImportChange.event_id.in_([item.id for _, item in changes]),
            ImportRun.id > run.id,
            ImportRun.undone_at.is_(None),
        )
        .order_by(ImportRun.id.desc())
        .limit(1)
    )
    if newer is not None:
        raise NewerImport(newer)
    removed = 0
    courses_left: set[Course] = set()
    for item in db.scalars(select(Event).where(Event.import_id == run.id)).unique():
        if item.course is not None:
            courses_left.add(item.course)
        db.delete(item)
        removed += 1
    db.flush()
    # A course this import made (no column says so: made no earlier than the import)
    # goes too once it has no events, so Settings doesn't keep an empty course.
    for course in courses_left:
        if course.created_at >= run.created_at and not db.scalar(select(Event.id).where(Event.course_id == course.id)):
            db.delete(course)
    for change, item in changes:
        _restore(item, change.before)
    run.undone_at = dt.datetime.now().replace(microsecond=0)
    return removed, len(changes)
