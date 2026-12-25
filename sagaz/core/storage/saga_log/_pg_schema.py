"""PostgreSQL DDL of the unified saga log (ADR-041).

Every table is tenant-scoped with the ADR-020 row-level security policy. On top
of it, a restrictive policy isolates writes by participant: a database role
registered as a participant's ``db_role`` in ``saga_participant`` may only
write rows of that participant (its activities, the events it publishes, its
deliveries, the deadlines it owns and the transactions it initiates). Roles not
registered as a participant (the platform: coordinators, the tracker,
migrations, operators) are not restricted. See :func:`service_role_grants` for
the matching privileges.
"""

from __future__ import annotations

from sagaz.core.storage.backends.postgresql._tenancy import tenant_isolation_sql

#: Table -> the column naming the participant that owns a row.
OWNER_COLUMN = {
    "saga_transaction": "initiator",
    "saga_activity": "participant",
    "saga_log_event": "source",
    "saga_delivery": "participant",
    "saga_deadline": "owner",
}

TABLES_SQL = """
CREATE TABLE IF NOT EXISTS saga_participant (
    tenant_id  TEXT NOT NULL DEFAULT 'default',
    name       TEXT NOT NULL,
    region     TEXT,
    owner      TEXT,
    db_role    TEXT,
    PRIMARY KEY (tenant_id, name)
);
CREATE INDEX IF NOT EXISTS idx_saga_participant_role ON saga_participant (db_role);

CREATE TABLE IF NOT EXISTS saga_transaction (
    tenant_id       TEXT        NOT NULL DEFAULT 'default',
    transaction_id  TEXT        NOT NULL,
    flow            TEXT        NOT NULL,
    coordination    TEXT        NOT NULL CHECK (coordination IN ('orchestrated', 'choreographed')),
    status          TEXT        NOT NULL,
    initiator       TEXT,
    started_at      TIMESTAMPTZ NOT NULL,
    ended_at        TIMESTAMPTZ,
    context         JSONB       NOT NULL DEFAULT '{}'::jsonb,
    version         INTEGER     NOT NULL DEFAULT 1,
    updated_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, transaction_id)
);
CREATE INDEX IF NOT EXISTS idx_saga_transaction_flow
    ON saga_transaction (tenant_id, flow, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_saga_transaction_status ON saga_transaction (status);

CREATE TABLE IF NOT EXISTS saga_activity (
    tenant_id       TEXT NOT NULL DEFAULT 'default',
    transaction_id  TEXT NOT NULL,
    activity_id     TEXT NOT NULL,
    participant     TEXT NOT NULL,
    name            TEXT NOT NULL,
    status          TEXT NOT NULL,
    attempt         INTEGER NOT NULL DEFAULT 1,
    region          TEXT,
    triggered_by    TEXT,
    result          JSONB,
    error           TEXT,
    started_at      TIMESTAMPTZ,
    ended_at        TIMESTAMPTZ,
    duration_ms     DOUBLE PRECISION,
    PRIMARY KEY (tenant_id, transaction_id, activity_id)
);
CREATE INDEX IF NOT EXISTS idx_saga_activity_participant
    ON saga_activity (tenant_id, participant, status);

CREATE TABLE IF NOT EXISTS saga_log_event (
    tenant_id       TEXT        NOT NULL DEFAULT 'default',
    transaction_id  TEXT        NOT NULL,
    sequence        BIGINT      NOT NULL,
    event_id        TEXT        NOT NULL UNIQUE,
    event_type      TEXT        NOT NULL,
    kind            TEXT        NOT NULL
        CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot',
                       'recovery')),
    source          TEXT,
    causation_id    TEXT,
    payload         JSONB       NOT NULL DEFAULT '{}'::jsonb,
    occurred_at     TIMESTAMPTZ NOT NULL,
    event_version   INTEGER     NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, transaction_id, sequence)
);
CREATE INDEX IF NOT EXISTS idx_saga_log_event_type ON saga_log_event (event_type, occurred_at);
-- The pivot kind (#720) and the recovery kind (#665, docs/reference/lifecycle-reports.md):
-- a table created before has a CHECK without 'recovery' (and maybe without 'pivot').
-- Found by what it checks, not by its name, it is replaced by one added NOT VALID: no
-- scan, since the rows already there passed a narrower check. Idempotent: a check that
-- allows 'recovery' (which also allows 'pivot') is left alone. Rows are not touched.
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%kind%'
          AND pg_get_constraintdef(oid) NOT LIKE '%recovery%'
    LOOP
        EXECUTE format('ALTER TABLE saga_log_event DROP CONSTRAINT %I', c.conname);
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND conname = 'saga_log_event_kind_check'
    ) THEN
        ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check
            CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot',
                       'recovery'))
            NOT VALID;
    END IF;
END $$;
-- Export order (ADR-013): the writing transaction's id. Exporters read only
-- rows below the oldest running transaction, so no later commit can land
-- before their position.
ALTER TABLE saga_log_event
    ADD COLUMN IF NOT EXISTS writer_xid xid8 NOT NULL DEFAULT pg_current_xact_id();
CREATE INDEX IF NOT EXISTS idx_saga_log_event_export
    ON saga_log_event (writer_xid, tenant_id, transaction_id, sequence);
-- Recording time (#747): when this log appended the entry, on the database's clock,
-- the one clock every writer shares. Added nullable, then given its default, so
-- the entries recorded before it stay NULL (unknown) instead of all taking the
-- migration's time; occurred_at is the event time, another axis, so it is not
-- copied in either.
ALTER TABLE saga_log_event ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMPTZ;
ALTER TABLE saga_log_event ALTER COLUMN recorded_at SET DEFAULT now();

CREATE TABLE IF NOT EXISTS saga_export_cursor (
    name        TEXT        PRIMARY KEY,
    position    TEXT        NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS saga_snapshot (
    tenant_id       TEXT        NOT NULL DEFAULT 'default',
    transaction_id  TEXT        NOT NULL,
    kind            TEXT        NOT NULL CHECK (kind IN ('projection', 'replay')),
    sequence        BIGINT      NOT NULL,
    state           JSONB       NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, transaction_id, kind, sequence)
);

CREATE TABLE IF NOT EXISTS saga_delivery (
    tenant_id    TEXT        NOT NULL DEFAULT 'default',
    participant  TEXT        NOT NULL,
    event_id     TEXT        NOT NULL,
    consumed_at  TIMESTAMPTZ NOT NULL,  -- recording time at this participant (#747)
    claimed_until TIMESTAMPTZ,  -- reserved while handled; NULL: consumed for good (#561)
    PRIMARY KEY (tenant_id, participant, event_id)
);
ALTER TABLE saga_delivery ADD COLUMN IF NOT EXISTS claimed_until TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS saga_deadline (
    tenant_id       TEXT        NOT NULL DEFAULT 'default',
    transaction_id  TEXT        NOT NULL,
    owner           TEXT        NOT NULL,
    due_at          TIMESTAMPTZ NOT NULL,
    claimed_until   TIMESTAMPTZ,
    event_due_at    TIMESTAMPTZ,  -- an event-time deadline (#749); NULL: processing time
    suspended_at    TIMESTAMPTZ,  -- held by a stop for forward recovery (#665)
    PRIMARY KEY (tenant_id, transaction_id, owner)
);
ALTER TABLE saga_deadline ADD COLUMN IF NOT EXISTS event_due_at TIMESTAMPTZ;
-- Set while a stop for forward recovery holds the deadline (#665): it is not claimed.
ALTER TABLE saga_deadline ADD COLUMN IF NOT EXISTS suspended_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_saga_deadline_due ON saga_deadline (due_at);

-- The archive is created LIKE saga_outbox: give it the column too, or the outbox's
-- export (saga_outbox UNION ALL saga_outbox_archive) fails when its schema ran first.
DO $$ BEGIN
    IF to_regclass('saga_outbox') IS NOT NULL THEN
        ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS log_event_id TEXT;
    END IF;
    IF to_regclass('saga_outbox_archive') IS NOT NULL THEN
        ALTER TABLE saga_outbox_archive ADD COLUMN IF NOT EXISTS log_event_id TEXT;
    END IF;
END $$;

-- Whether the connected role may write rows owned by participant p: platform
-- roles (not registered as any participant's db_role) always may; a service
-- role only for its own participant(s). SECURITY DEFINER so it can read the
-- registry whatever the caller's grants; inside it current_user is the owner,
-- so the caller is session_user (the role the service logged in as).
CREATE OR REPLACE FUNCTION sagaz_may_write_as(p TEXT) RETURNS BOOLEAN
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $fn$
    SELECT NOT EXISTS (SELECT 1 FROM saga_participant WHERE db_role = session_user)
        OR EXISTS (SELECT 1 FROM saga_participant WHERE db_role = session_user AND name = p)
$fn$;
"""


def _participant_policies(table: str, column: str) -> str:
    name = "sagaz_participant_writes"
    check = f"sagaz_may_write_as({column})"
    return f"""
    DROP POLICY IF EXISTS {name}_insert ON {table};
    CREATE POLICY {name}_insert ON {table} AS RESTRICTIVE FOR INSERT WITH CHECK ({check});
    DROP POLICY IF EXISTS {name}_update ON {table};
    CREATE POLICY {name}_update ON {table} AS RESTRICTIVE FOR UPDATE
        USING ({check}) WITH CHECK ({check});
    DROP POLICY IF EXISTS {name}_delete ON {table};
    CREATE POLICY {name}_delete ON {table} AS RESTRICTIVE FOR DELETE USING ({check});
    """


def _participant_registry_isolation() -> str:
    # Tenant-scoped without FORCE: the owner (the platform role that runs the
    # schema and owns sagaz_may_write_as) reads every tenant's registry.
    return tenant_isolation_sql("saga_participant").replace(
        "ALTER TABLE saga_participant FORCE ROW LEVEL SECURITY;",
        "ALTER TABLE saga_participant NO FORCE ROW LEVEL SECURITY;",
    )


SCHEMA_SQL = (
    TABLES_SQL
    + _participant_registry_isolation()
    + "".join(
        tenant_isolation_sql(table)
        for table in (
            "saga_transaction",
            "saga_activity",
            "saga_log_event",
            "saga_snapshot",
            "saga_delivery",
            "saga_deadline",
        )
    )
    + "".join(_participant_policies(t, c) for t, c in OWNER_COLUMN.items())
)


def service_role_grants(role: str) -> str:
    """Privileges for a service's database role (register it in ``saga_participant``).

    The log is append-only for services: ``INSERT`` and ``SELECT``, no
    ``UPDATE`` or ``DELETE``. The participant registry is read-only.
    """
    if not role.replace("_", "").isalnum():
        msg = f"Invalid role name {role!r}"
        raise ValueError(msg)
    return f"""
    GRANT SELECT ON saga_participant TO {role};
    GRANT SELECT ON sagaz_schema_version TO {role};
    GRANT SELECT, INSERT ON saga_log_event TO {role};
    GRANT INSERT ON saga_outbox TO {role};
    GRANT SELECT, INSERT, UPDATE ON saga_transaction, saga_activity, saga_snapshot TO {role};
    GRANT SELECT, INSERT, UPDATE, DELETE ON saga_delivery, saga_deadline TO {role};
    """
