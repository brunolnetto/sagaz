"""Saga analytics in Flink SQL over the exported saga log (ADR-013, #483).

The reports read the table the Fluss exporter writes, ``saga_log_event``, and
nothing else: every transaction's status is in its lifecycle events.

- **Orchestrated sagas:** ``SagaStarted``, ``CompensationStarted``,
  ``SagaCompleted``, ``SagaRolledBack``, ``SagaPartiallyCommitted``,
  ``SagaStoppedForRecovery``, ``SagaResumed`` (``executing``), ``SagaResolved`` (its
  ``resolution``) and ``SagaFailed`` (docs/reference/saga-lifecycle.md). A resume or a
  resolution counts only after ``SagaStoppedForRecovery``, as in ``SagaSummaryProjection``.
- **Choreographed transactions:** the tracker's ``TransactionStatusChanged``.

Run them in batch (``SET 'execution.runtime-mode' = 'batch'``) over the
Iceberg table, ``iceberg.sagaz.saga_log_event``. It is behind the log by the
table's freshness (``sagaz analytics export --freshness``). The ranking and
windows they use need batch mode; in streaming, Flink only supports Top-N
rankings and windows on a watermarked time attribute. :data:`FLOW_SUMMARY` has the semantics of the embedded pipeline's
``SagaQueries.FLOW_SUMMARY`` (ADR-043), so the two agree on the same log::

    sagaz analytics flink-sql flow-summary --table iceberg.sagaz.saga_log_event

Flink 1.20 has no ``PERCENTILE``: p50 and p95 interpolate linearly between the
ranked durations, as ``PERCENTILE_CONT`` does.
"""

from __future__ import annotations

import re

#: ``table``, ``database.table`` or ``catalog.database.table``: plain identifiers only, since
#: the name is pasted into the SQL.
_TABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}")

_STATUS = """
    CASE
        WHEN `kind` <> 'lifecycle' THEN CAST(NULL AS STRING)
        WHEN `event_type` = 'SagaStarted' THEN 'executing'
        WHEN `event_type` = 'CompensationStarted' THEN 'compensating'
        WHEN `event_type` = 'SagaCompleted' THEN 'completed'
        WHEN `event_type` = 'SagaRolledBack' THEN 'rolled_back'
        WHEN `event_type` = 'SagaPartiallyCommitted' THEN 'partially_committed'
        WHEN `event_type` = 'SagaStoppedForRecovery' THEN 'forward_recovery'
        WHEN `event_type` = 'SagaResumed' THEN 'executing'  -- the stopped run goes on (#715)
        WHEN `event_type` = 'SagaResolved'
                AND JSON_VALUE(`payload`, '$.resolution') IN ('completed', 'partially_committed')
            THEN JSON_VALUE(`payload`, '$.resolution')
        WHEN `event_type` = 'SagaFailed' THEN 'failed'
        WHEN `event_type` = 'TransactionStatusChanged'
            -- a choreographed rollback was 'compensated' before 2.6.0 (#572)
            THEN REPLACE(JSON_VALUE(`payload`, '$.status'), 'compensated', 'rolled_back')
    END"""


def _percentile(p: float) -> str:
    """Linear interpolation over rows ranked ``rn`` of ``n`` (PERCENTILE_CONT)."""
    low = f"(CAST(FLOOR((n - 1) * {p}) AS BIGINT) + 1)"
    frac = f"((n - 1) * {p} - FLOOR((n - 1) * {p}))"
    at_low = f"MAX(CASE WHEN rn = {low} THEN duration_ms END)"
    at_next = f"MAX(CASE WHEN rn = {low} + 1 THEN duration_ms END)"
    return f"ROUND({at_low} + MAX({frac}) * (COALESCE({at_next}, {at_low}) - {at_low}), 2)"


FLOW_SUMMARY = f"""
WITH events AS (
    SELECT `tenant_id`, `transaction_id`, `coordination`, `flow`, `kind`, `sequence`,
           `event_type`, `occurred_at_ms`, {_STATUS.strip()} AS status
    FROM {{table}}
),
changes AS (  -- each status change, with the status before it
    SELECT *, LAG(status) OVER (
        PARTITION BY `tenant_id`, `transaction_id` ORDER BY `sequence`) AS previous
    FROM events WHERE status IS NOT NULL
),
latest AS (  -- each transaction's last status
    SELECT `tenant_id`, `transaction_id`, status, `occurred_at_ms` AS status_ms
    FROM (
        SELECT *, ROW_NUMBER() OVER (
            PARTITION BY `tenant_id`, `transaction_id` ORDER BY `sequence` DESC) AS rn
        FROM changes
        -- a resume or a resolution leaves only forward_recovery (#715)
        WHERE `event_type` NOT IN ('SagaResumed', 'SagaResolved')
              OR previous = 'forward_recovery'
    ) WHERE rn = 1
),
transactions AS (
    SELECT `tenant_id`, `transaction_id`,
           MAX(`coordination`) AS coordination, MAX(`flow`) AS flow,
           MIN(`occurred_at_ms`) AS first_ms,
           MIN(CASE WHEN `kind` <> 'lifecycle' THEN `occurred_at_ms` END) AS first_event_ms,
           MAX(CASE WHEN `kind` <> 'lifecycle' THEN `occurred_at_ms` END) AS last_event_ms
    FROM events GROUP BY `tenant_id`, `transaction_id`
),
flows AS (
    SELECT t.coordination, t.flow, COALESCE(l.status, 'executing') AS status,
           CASE  -- the embedded pipeline's durations
               WHEN t.coordination = 'choreographed'
                    AND COALESCE(l.status, 'executing')
                        IN ('completed', 'rolled_back', 'partially_committed', 'failed')
                   THEN CAST(t.last_event_ms - t.first_event_ms AS DOUBLE)
               WHEN t.coordination = 'orchestrated'
                    AND l.status IN ('completed', 'rolled_back', 'partially_committed')
                   THEN CAST(l.status_ms - t.first_ms AS DOUBLE)
           END AS duration_ms
    FROM transactions t
    LEFT JOIN latest l ON l.`tenant_id` = t.`tenant_id` AND l.`transaction_id` = t.`transaction_id`
),
counts AS (
    SELECT coordination, flow,
           COUNT(*) AS transactions,
           COUNT(*) FILTER (WHERE status = 'completed') AS completed,
           COUNT(*) FILTER (WHERE status = 'rolled_back') AS rolled_back,
           COUNT(*) FILTER (WHERE status = 'rolled_back') AS compensated,  -- old name, until 3.0
           COUNT(*) FILTER (WHERE status = 'partially_committed') AS partially_committed,
           COUNT(*) FILTER (WHERE status = 'forward_recovery') AS forward_recovery,
           COUNT(*) FILTER (WHERE status = 'failed') AS failed,
           COUNT(*) FILTER (WHERE status IN ('executing', 'compensating')) AS in_flight,
           -- forward_recovery has not ended: it is in neither part of the rate
           ROUND(100.0 * COUNT(*) FILTER (
                   WHERE status IN ('rolled_back', 'partially_committed', 'failed'))
               / NULLIF(COUNT(*) FILTER (WHERE status IN (
                   'completed', 'rolled_back', 'partially_committed', 'failed')), 0), 2)
               AS compensation_rate_pct
    FROM flows GROUP BY coordination, flow
),
ranked AS (
    SELECT coordination, flow, duration_ms,
           ROW_NUMBER() OVER (PARTITION BY coordination, flow ORDER BY duration_ms) AS rn,
           COUNT(*) OVER (PARTITION BY coordination, flow) AS n
    FROM flows WHERE duration_ms IS NOT NULL
),
percentiles AS (
    SELECT coordination, flow,
           {_percentile(0.5)} AS p50_duration_ms,
           {_percentile(0.95)} AS p95_duration_ms
    FROM ranked GROUP BY coordination, flow
)
SELECT c.coordination, c.flow, c.transactions, c.completed, c.rolled_back, c.compensated,
       c.partially_committed, c.forward_recovery, c.failed, c.in_flight,
       c.compensation_rate_pct, p.p50_duration_ms, p.p95_duration_ms
FROM counts c
LEFT JOIN percentiles p ON p.coordination = c.coordination AND p.flow = c.flow
ORDER BY c.transactions DESC, c.coordination, c.flow
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

THROUGHPUT = """
SELECT `coordination`, `flow`,
       window_start, window_end,
       COUNT(DISTINCT `transaction_id`) AS transactions,
       COUNT(*) AS events,
       COUNT(*) FILTER (WHERE `kind` = 'compensate') AS compensations_requested
FROM TABLE(TUMBLE(TABLE {table}, DESCRIPTOR(`occurred_at`), INTERVAL '1' MINUTE))
GROUP BY `coordination`, `flow`, window_start, window_end
"""

#: Report name -> Flink SQL with a ``{table}`` placeholder.
REPORTS: dict[str, str] = {
    "flow-summary": FLOW_SUMMARY,
    "throughput": THROUGHPUT,
}


def report(name: str, table: str = "iceberg.sagaz.saga_log_event") -> str:
    """The Flink SQL of report *name* over *table* (``catalog.database.table``)."""
    try:
        sql = REPORTS[name]
    except KeyError:
        msg = f"Unknown report {name!r}: one of {', '.join(sorted(REPORTS))}"
        raise ValueError(msg) from None
    if not _TABLE.fullmatch(table):
        msg = f"invalid table {table!r}: use catalog.database.table, with letters, digits and '_'"
        raise ValueError(msg)
    return sql.replace("{table}", table).strip() + "\n"
