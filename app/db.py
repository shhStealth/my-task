from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    is_sqlite = url.startswith("sqlite")
    engine = create_engine(url, connect_args={"check_same_thread": False} if is_sqlite else {})
    if is_sqlite:
        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    return engine


def add_missing_columns(engine) -> None:
    """Tiny forward-only migration: add any model columns missing from existing tables.
    (New columns are nullable or have defaults, so ALTER TABLE ADD COLUMN is enough.)"""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in existing:
                    ddl = col.type.compile(dialect=engine.dialect)
                    if col.server_default is not None:
                        ddl += f" DEFAULT {col.server_default.arg}"
                    conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}'))


def drop_legacy_unique(engine, table_name: str, columns: tuple[str, ...]) -> bool:
    """SQLite can't drop a UNIQUE constraint, so rebuild the table from the current model if an old
    UNIQUE(columns) constraint is still present. Rows (and ids, so foreign keys) are preserved."""
    from sqlalchemy import text
    if engine.dialect.name != "sqlite":
        return False
    with engine.connect() as conn:
        legacy = False
        for idx in conn.execute(text(f'PRAGMA index_list("{table_name}")')).mappings():
            if idx["unique"] and idx["origin"] == "u":
                cols = tuple(r["name"] for r in conn.execute(text(f'PRAGMA index_info("{idx["name"]}")')).mappings())
                legacy = legacy or cols == columns
        conn.commit()  # end the implicit transaction opened by the PRAGMA reads
        if not legacy:
            return False
        table = Base.metadata.tables[table_name]
        names = ", ".join(f'"{c.name}"' for c in table.columns)
        conn.execute(text("PRAGMA foreign_keys=OFF"))  # must be set outside a transaction
        conn.commit()
        try:
            with conn.begin():
                conn.execute(text(f'CREATE TABLE "_old_{table_name}" AS SELECT * FROM "{table_name}"'))
                conn.execute(text(f'DROP TABLE "{table_name}"'))
                table.create(conn)
                conn.execute(text(f'INSERT INTO "{table_name}" ({names}) SELECT {names} FROM "_old_{table_name}"'))
                conn.execute(text(f'DROP TABLE "_old_{table_name}"'))
                if conn.execute(text(f'PRAGMA foreign_key_check("{table_name}")')).first():
                    raise RuntimeError(f"Foreign key check failed rebuilding {table_name}")
        finally:
            conn.execute(text("PRAGMA foreign_keys=ON"))
            conn.commit()
    return True


def make_sessionmaker(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)
