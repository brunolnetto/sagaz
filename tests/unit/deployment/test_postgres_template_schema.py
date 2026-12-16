"""The deployment templates create no sagaz table with a schema of their own (#939, #944).

The storage backends create their tables with ``CREATE TABLE IF NOT EXISTS``: a table a
template created first is kept as it is, so a template's own version of ``saga_outbox``
or ``consumer_inbox`` would make the backends fail on their first insert or claim.

The templates' SQL (``.sql`` files, and SQL inlined in shell scripts and manifests) is
compared with the DDL sagaz runs. ``tests/integration/test_postgres_template_schema.py``
applies the SQL files to a real database and runs the backends on it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RESOURCES = ROOT / "sagaz" / "deployment" / "resources"
TEMPLATE_SUFFIXES = {".sql", ".sh", ".yaml", ".yml"}

_CREATE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(\w+)\s*\(", re.IGNORECASE
)
_ADD_COLUMN = re.compile(
    r"ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", re.IGNORECASE
)
_NOT_COLUMNS = {"constraint", "primary", "unique", "foreign", "check", "exclude"}


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _body(sql: str, start: int) -> str:
    """The text between the parenthesis opened before ``start`` and its match."""
    depth = 1
    for index in range(start, len(sql)):
        depth += {"(": 1, ")": -1}.get(sql[index], 0)
        if depth == 0:
            return sql[start:index]
    message = f"unbalanced CREATE TABLE at {start}"
    raise AssertionError(message)


def _items(body: str) -> list[str]:
    items, depth, current = [], 0, []
    for char in body:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    items.append("".join(current).strip())
    return [item for item in items if item]


def created_tables(sql: str) -> dict[str, frozenset[str] | None]:
    """Each table ``sql`` creates, with its columns (None: ``LIKE`` another table)."""
    sql = _strip_comments(sql)
    tables: dict[str, frozenset[str] | None] = {}
    for match in _CREATE.finditer(sql):
        items = _items(_body(sql, match.end()))
        if any(item.split()[0].lower() == "like" for item in items):
            tables[match.group(1).lower()] = None
            continue
        tables[match.group(1).lower()] = frozenset(
            item.split()[0].strip('"').lower()
            for item in items
            if item.split()[0].lower() not in _NOT_COLUMNS
        )
    return tables


def sagaz_tables() -> dict[str, frozenset[str] | None]:
    """The PostgreSQL tables sagaz creates, with their columns after its upgrades."""
    from sagaz.choreography.state import _pg_stops, postgresql
    from sagaz.core.storage.backends.postgresql import (
        _outbox_schema,
        _saga_schema,
        _schema_version,
        _snapshot_schema,
    )
    from sagaz.core.storage.event_store import postgresql as event_store
    from sagaz.core.storage.saga_log import _pg_schema

    ddl = "\n".join(
        [
            _outbox_schema.OUTBOX_SCHEMA,
            _saga_schema.SAGA_TABLES_SQL,
            _snapshot_schema.SNAPSHOT_TABLES_SQL,
            _schema_version.VERSION_TABLE,
            event_store.SCHEMA,
            _pg_schema.SCHEMA_SQL,
            postgresql.SCHEMA,
            _pg_stops.STOPS_SCHEMA,
        ]
    )
    tables = created_tables(ddl)
    for table, column in _ADD_COLUMN.findall(_strip_comments(ddl)):
        columns = tables.get(table.lower())
        if columns is not None:
            tables[table.lower()] = columns | {column.lower()}
    return tables


def sagaz_table_names() -> set[str]:
    """Every table name a non-SQLite sagaz module creates, found in the source."""
    names: set[str] = set()
    for path in (ROOT / "sagaz").rglob("*.py"):
        if "sqlite" in path.name or "examples" in path.parts or "deployment" in path.parts:
            continue
        names |= {m.lower() for m in _CREATE.findall(path.read_text(encoding="utf-8"))}
    return names


def template_files() -> list[Path]:
    return sorted(p for p in RESOURCES.rglob("*") if p.suffix in TEMPLATE_SUFFIXES)


def conflicts(template_sql: str) -> list[str]:
    """The sagaz tables ``template_sql`` creates with other columns than sagaz's."""
    ours = sagaz_tables()
    names = sagaz_table_names() | set(ours)
    found = []
    for table, columns in created_tables(template_sql).items():
        if table not in names:
            continue
        if table not in ours or columns is None or columns != ours[table]:
            found.append(table)
    return sorted(found)


def test_the_parser_reads_sagaz_columns():
    tables = sagaz_tables()
    assert {"event_id", "tenant_id", "routing_key", "partition_key"} <= tables["saga_outbox"]
    assert {"consumed_at", "tenant_id"} <= tables["consumer_inbox"]
    assert {"tenant_id", "saga_id", "configuration"} <= tables["sagas"]
    assert {"saga_outbox", "saga_log_event", "choreography_actions"} <= sagaz_table_names()


def test_a_template_outbox_of_its_own_is_a_conflict():
    """The table the HA template used to create (#939) is reported."""
    old = """
    CREATE TABLE IF NOT EXISTS saga_outbox (
        id BIGSERIAL, event_id UUID NOT NULL, topic VARCHAR(255) NOT NULL,
        payload JSONB NOT NULL, created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        PRIMARY KEY (id, created_at)
    ) PARTITION BY RANGE (created_at);
    CREATE TABLE IF NOT EXISTS partition_metadata (table_name TEXT);
    """
    assert conflicts(old) == ["saga_outbox"]


@pytest.mark.parametrize("path", template_files(), ids=lambda p: str(p.relative_to(RESOURCES)))
def test_templates_create_no_sagaz_table_of_their_own(path: Path):
    found = conflicts(path.read_text(encoding="utf-8"))
    assert not found, (
        f"{path.relative_to(ROOT)} creates {found} with a schema other than sagaz's. "
        "Let the storage backends create their tables (initialize())."
    )


def test_the_templates_create_no_table_nothing_uses():
    """Tables of the old partitioning template that no sagaz code reads or writes."""
    unused = {"saga_executions", "saga_audit_log", "partition_metadata", "saga_instance"}
    for path in template_files():
        assert not unused & set(created_tables(path.read_text(encoding="utf-8"))), path
