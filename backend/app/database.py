# The connection to the SQLite file, and the session each request works with.

import os
import unicodedata

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings

settings = get_settings()
os.makedirs(settings.data_dir, exist_ok=True)

engine = create_engine(
    f"sqlite:///{os.path.join(settings.data_dir, 'agenda.db')}",
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


# The typographic marks Word, Moodle and mail programs put in by themselves, and
# the plain ones a keyboard types: the same title can come written either way.
_PLAIN_MARKS = str.maketrans(dict.fromkeys("’‘ʼ′´`", "'") | dict.fromkeys("“”„", '"') | dict.fromkeys("‐‑‒–—−", "-"))


def fold(value: str | None) -> str:
    """Lowercase, no accents, plain quotes and dashes: searching "remise" finds "Remise",
    "réunion" finds "Reunion", and "d'essai" finds "d’essai". Never stored, only compared."""
    decomposed = unicodedata.normalize("NFKD", (value or "").translate(_PLAIN_MARKS))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


@event.listens_for(engine, "connect")
def _on_connect(connection, _record):
    # SQLite only enforces foreign keys when asked, on each connection.
    connection.execute("PRAGMA foreign_keys=ON")
    # Makes fold() usable inside SQL, for the search.
    connection.create_function("fold", 1, fold, deterministic=True)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def add_missing_columns() -> None:
    """Tiny forward-only migration, so a new version keeps the events already on
    the server: create_all() never alters existing tables, so add any *nullable*
    column a model gained since the table was created."""
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing or not column.nullable:
                    continue
                col_type = column.type.compile(dialect=engine.dialect)
                conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {column.name} {col_type}"))
            # ALTER TABLE adds a column but not its index (index=True on the model).
            for index in table.indexes:
                index.create(conn, checkfirst=True)
