# The database tables: courses, events, the imports that added events, and a
# small key-value table for things to remember (like the import box's text).
# Calendars (School, Personal, Work...) and each week's to-do list are at the end.
# Dates and times are local and stored as they are: one user, one timezone.

import datetime as dt

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, String, Text, Time, delete, event
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def _now() -> dt.datetime:
    return dt.datetime.now().replace(microsecond=0)


class Course(Base):
    __tablename__ = "courses"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(20), unique=True)  # always uppercase, e.g. ABC123
    name: Mapped[str | None] = mapped_column(String(200))
    color: Mapped[str] = mapped_column(String(7))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)

    events: Mapped[list["Event"]] = relationship(back_populates="course")


class ImportRun(Base):
    """One press of "Add to calendar" (stage 2): what it did, so it can be undone."""

    __tablename__ = "imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    source: Mapped[str] = mapped_column(String(10), default="other")  # moodle, email, other or manual
    line_count: Mapped[int] = mapped_column(Integer, default=0)
    added: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    undone_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class Event(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(10), default="other")  # an English key, see schemas.EventType
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    # No start time: all day. A deadline has a start (when it's due) and no end.
    start_time: Mapped[dt.time | None] = mapped_column(Time)
    end_time: Mapped[dt.time | None] = mapped_column(Time)
    location: Mapped[str | None] = mapped_column(String(200))
    details: Mapped[str | None] = mapped_column(Text)
    # Where it came from: the Moodle page, or "Email: subject, date".
    source_link: Mapped[str | None] = mapped_column(String(500))
    # The same id on every event made by one "weekly until" line.
    series_id: Mapped[str | None] = mapped_column(String(32), index=True)
    import_id: Mapped[int | None] = mapped_column(ForeignKey("imports.id"), index=True)
    done: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    course: Mapped[Course | None] = relationship(back_populates="events", lazy="joined")
    # Which calendar it's on. Nullable only so add_missing_columns can add it to an
    # older database; startup puts any event without one on the first calendar.
    calendar_id: Mapped[int | None] = mapped_column(ForeignKey("calendars.id"), index=True)
    calendar: Mapped["Calendar | None"] = relationship(lazy="joined")

    @property
    def course_code(self) -> str | None:
        return self.course.code if self.course else None

    @property
    def course_color(self) -> str | None:
        return self.course.color if self.course else None

    @property
    def calendar_name(self) -> str | None:
        return self.calendar.name if self.calendar else None


class AppState(Base):
    """Small things to remember between page loads, like the import box's text."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


# --- Calendars and this week's list ---


class Calendar(Base):
    """One of the tabs above the views: School, Personal, Work... Every event and
    every to-do belongs to one."""

    __tablename__ = "calendars"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Unique whatever the case ("work" and "Work" would be confusing): checked in routers/calendars.py.
    name: Mapped[str] = mapped_column(String(40), unique=True)
    position: Mapped[int] = mapped_column(Integer, default=0)  # the order of the tabs, from 0
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class Todo(Base):
    """One line of a week's list: something to get done that week, not on a set day."""

    __tablename__ = "todos"

    id: Mapped[int] = mapped_column(primary_key=True)
    week: Mapped[dt.date] = mapped_column(Date, index=True)  # always that week's Monday
    calendar_id: Mapped[int] = mapped_column(ForeignKey("calendars.id"), index=True)
    text: Mapped[str] = mapped_column(String(300))
    done: Mapped[bool] = mapped_column(default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)  # the order in the list
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    calendar: Mapped[Calendar] = relationship(lazy="joined")

    @property
    def calendar_name(self) -> str:
        return self.calendar.name


class ImportChange(Base):
    """An event an import changed, with its values from before, so undoing the
    import can put them back. event_id is a plain number, not a link. It goes away
    with its event (below)."""

    __tablename__ = "import_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"), index=True)
    event_id: Mapped[int] = mapped_column(Integer)
    before: Mapped[dict] = mapped_column(JSON)


@event.listens_for(Event, "after_delete")
def _forget_its_changes(_mapper, connection, item: Event) -> None:
    """SQLite gives a deleted event's id to a later one: a change left behind would
    make an undo overwrite that other event. Here, so that every way of deleting an
    event (by hand, its series, course, calendar or import) goes through it."""
    changes = ImportChange.__table__
    connection.execute(delete(changes).where(changes.c.event_id == item.id))


# --- Claude's connector (app/mcp/) ---
# No accounts: every token belongs to the owner. Codes and tokens are stored as
# SHA-256 hashes only, so a copy of the database can't be used to connect.


class McpClient(Base):
    """A Claude app (web, desktop, phone) that registered itself as a connector."""

    __tablename__ = "mcp_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    redirect_uris: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=_now)


class McpAuthCode(Base):
    """The code a successful login hands to Claude, traded once for tokens within minutes."""

    __tablename__ = "mcp_auth_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(64))
    redirect_uri: Mapped[str] = mapped_column(String(255))
    code_challenge: Mapped[str] = mapped_column(String(128))  # PKCE, S256
    password_mark: Mapped[str] = mapped_column(String(16))  # see McpToken
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime)


class McpToken(Base):
    """An access token (sent with every /mcp request, 1 hour) or the refresh
    token that gets the next one (MCP_TOKEN_DAYS, replaced at each use)."""

    __tablename__ = "mcp_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(16))  # access | refresh
    client_id: Mapped[str] = mapped_column(String(64))
    # A short fingerprint of MCP_PASSWORD_HASH when the token was made: a new
    # password gives a new fingerprint, and every older token stops working.
    password_mark: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
