"""
DDL for the PostgreSQL outbox tables (``saga_outbox`` and its archive), applied
idempotently by ``PostgreSQLOutboxStorage.initialize``.

The ``consumer_inbox`` table of 2.x is no longer created (3.0, #700): consumers
deduplicate in the saga log's ``saga_delivery``, and ``sagaz migrate unify`` copies
the old rows there. An existing table is left alone.

The tenant column and row-level security (ADR-020) are added last, so existing
rows are migrated to the default tenant.
"""

from sagaz.core.storage.backends.postgresql._outbox_tenancy import OUTBOX_TENANCY_SCHEMA

# SQL for creating the outbox schema
_BASE_SCHEMA = """
-- Outbox table for pending messages
CREATE TABLE IF NOT EXISTS saga_outbox (
    event_id        UUID PRIMARY KEY,
    saga_id         VARCHAR(255) NOT NULL,
    aggregate_type  VARCHAR(255) NOT NULL DEFAULT 'saga',
    aggregate_id    VARCHAR(255) NOT NULL,
    event_type      VARCHAR(255) NOT NULL,
    payload         JSONB NOT NULL,
    headers         JSONB NOT NULL DEFAULT '{}',
    status          VARCHAR(50) NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_at      TIMESTAMPTZ,
    sent_at         TIMESTAMPTZ,
    retry_count     INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    worker_id       VARCHAR(255),
    dead_letter_at  TIMESTAMPTZ,
    dead_letter_reason TEXT,
    error_type      VARCHAR(255),
    error_classification VARCHAR(255),
    error_fingerprint VARCHAR(255),
    replay_count    INTEGER NOT NULL DEFAULT 0,
    routing_key     VARCHAR(255),
    partition_key   VARCHAR(255),

    -- Indexes for common queries
    CONSTRAINT valid_status CHECK (
        status IN ('pending', 'claimed', 'sent', 'failed', 'dead_letter')
    )
);

-- Index for claiming pending events efficiently
CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON saga_outbox (created_at)
    WHERE status = 'pending';

-- Index for finding stuck events
CREATE INDEX IF NOT EXISTS idx_outbox_claimed_at
    ON saga_outbox (claimed_at)
    WHERE status = 'claimed';

-- Index for looking up events by saga
CREATE INDEX IF NOT EXISTS idx_outbox_saga_id
    ON saga_outbox (saga_id);

-- Archive table for sent events (optional partitioning)
CREATE TABLE IF NOT EXISTS saga_outbox_archive (
    LIKE saga_outbox INCLUDING ALL
);

ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS dead_letter_at TIMESTAMPTZ;
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS dead_letter_reason TEXT;
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS error_type VARCHAR(255);
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS error_classification VARCHAR(255);
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS error_fingerprint VARCHAR(255);
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS replay_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS routing_key VARCHAR(255);
ALTER TABLE saga_outbox ADD COLUMN IF NOT EXISTS partition_key VARCHAR(255);
ALTER TABLE saga_outbox_archive ADD COLUMN IF NOT EXISTS routing_key VARCHAR(255);
ALTER TABLE saga_outbox_archive ADD COLUMN IF NOT EXISTS partition_key VARCHAR(255);

-- Index for the dead letter queue's size and age (the worker's metrics, #736)
CREATE INDEX IF NOT EXISTS idx_outbox_dead_letter
    ON saga_outbox ((COALESCE(dead_letter_at, created_at)))
    WHERE status = 'dead_letter';
"""

OUTBOX_SCHEMA = _BASE_SCHEMA + OUTBOX_TENANCY_SCHEMA
