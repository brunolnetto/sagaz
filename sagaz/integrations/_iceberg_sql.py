"""The Iceberg flow summary's SQL, in DuckDB (ADR-013).

Same semantics as ``sagaz.integrations.flink_sql.FLOW_SUMMARY``: the two are the same
SQL in two dialects. Orchestrated sagas take their status from their lifecycle events,
``SagaResumed`` (``executing``) and ``SagaResolved`` (its ``resolution``) included; those
two count only after ``SagaStoppedForRecovery``, as in ``SagaSummaryProjection`` (#715).
"""

from __future__ import annotations

#: The flow summary over the exported log, in DuckDB. Same semantics as
#: ``sagaz.integrations.flink_sql.FLOW_SUMMARY``.
FLOW_SUMMARY = """
WITH events AS (
    SELECT tenant_id, transaction_id, coordination, flow, kind, sequence, event_type,
           occurred_at_ms,
        CASE
            WHEN kind <> 'lifecycle' THEN NULL
            WHEN event_type = 'SagaStarted' THEN 'executing'
            WHEN event_type = 'CompensationStarted' THEN 'compensating'
            WHEN event_type = 'SagaCompleted' THEN 'completed'
            WHEN event_type = 'SagaRolledBack' THEN 'rolled_back'
            WHEN event_type = 'SagaPartiallyCommitted' THEN 'partially_committed'
            WHEN event_type = 'SagaStoppedForRecovery' THEN 'forward_recovery'
            WHEN event_type = 'SagaResumed' THEN 'executing'  -- the stopped run goes on (#715)
            WHEN event_type = 'SagaResolved'
                    AND json_extract_string(payload, '$.resolution')
                        IN ('completed', 'partially_committed')
                THEN json_extract_string(payload, '$.resolution')
            WHEN event_type = 'SagaFailed' THEN 'failed'
            WHEN event_type = 'TransactionStatusChanged'
                -- a choreographed rollback was 'compensated' before 2.6.0 (#572)
                THEN replace(json_extract_string(payload, '$.status'), 'compensated', 'rolled_back')
        END AS status
    FROM log
),
changes AS (  -- each status change, with the status before it
    SELECT *, LAG(status) OVER (
        PARTITION BY tenant_id, transaction_id ORDER BY sequence) AS previous
    FROM events WHERE status IS NOT NULL
),
latest AS (
    SELECT tenant_id, transaction_id, status, occurred_at_ms AS status_ms
    FROM changes
    -- a resume or a resolution leaves only forward_recovery (#715)
    WHERE event_type NOT IN ('SagaResumed', 'SagaResolved') OR previous = 'forward_recovery'
    QUALIFY ROW_NUMBER() OVER (
        PARTITION BY tenant_id, transaction_id ORDER BY sequence DESC) = 1
),
transactions AS (
    SELECT tenant_id, transaction_id,
           MAX(coordination) AS coordination, MAX(flow) AS flow,
           MIN(occurred_at_ms) AS first_ms,
           MIN(occurred_at_ms) FILTER (WHERE kind <> 'lifecycle') AS first_event_ms,
           MAX(occurred_at_ms) FILTER (WHERE kind <> 'lifecycle') AS last_event_ms
    FROM events GROUP BY tenant_id, transaction_id
),
flows AS (
    SELECT t.coordination, t.flow, COALESCE(l.status, 'executing') AS status,
           CASE
               WHEN t.coordination = 'choreographed'
                    AND COALESCE(l.status, 'executing') IN (
                        'completed', 'rolled_back', 'partially_committed', 'failed')
                   THEN CAST(t.last_event_ms - t.first_event_ms AS DOUBLE)
               WHEN t.coordination = 'orchestrated' AND l.status IN (
                        'completed', 'rolled_back', 'partially_committed')
                   THEN CAST(l.status_ms - t.first_ms AS DOUBLE)
           END AS duration_ms
    FROM transactions t
    LEFT JOIN latest l USING (tenant_id, transaction_id)
)
SELECT coordination, flow,
       COUNT(*) AS transactions,
       COUNT(*) FILTER (WHERE status = 'completed') AS completed,
       COUNT(*) FILTER (WHERE status = 'rolled_back') AS rolled_back,
       COUNT(*) FILTER (WHERE status = 'rolled_back') AS compensated,  -- old name, until 3.0
       COUNT(*) FILTER (WHERE status = 'partially_committed') AS partially_committed,
       COUNT(*) FILTER (WHERE status = 'forward_recovery') AS forward_recovery,
       COUNT(*) FILTER (WHERE status = 'failed') AS failed,
       COUNT(*) FILTER (WHERE status IN ('executing', 'compensating')) AS in_flight,
       ROUND(100.0 * COUNT(*) FILTER (WHERE status IN ('rolled_back', 'partially_committed', 'failed'))
           / NULLIF(COUNT(*) FILTER (WHERE status IN (
               'completed', 'rolled_back', 'partially_committed', 'failed')), 0),
           2) AS compensation_rate_pct,  -- forward_recovery has not ended: in neither part
       ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY duration_ms), 2) AS p50_duration_ms,
       ROUND(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY duration_ms), 2) AS p95_duration_ms
FROM flows
GROUP BY coordination, flow
ORDER BY transactions DESC, coordination, flow
"""
