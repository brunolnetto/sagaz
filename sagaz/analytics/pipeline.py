"""
SagaAnalyticsPipeline — Bronze → Silver → Gold medallion promotion.

This class ingests raw saga records (Bronze), validates and normalises them
(Silver), then makes pre-aggregated Gold tables available for querying via
built-in DuckDB SQL.

It is intentionally **decoupled** from sagaz core: it is never imported
outside ``sagaz/analytics/`` and is only activated via the ``sagaz[analytics]``
optional extra.

Usage — straight from the unified saga log (the OLTP side is read-only)::

    pipeline = SagaAnalyticsPipeline(saga_log)     # a SagaLogStore (ADR-041)
    stats = await pipeline.run()                   # Bronze → Silver → Gold
    latency_rows = pipeline.query(SagaQueries.STEP_LATENCY)

Or from records you already have::

    from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries

    pipeline = SagaAnalyticsPipeline()
    pipeline.load_from_records(saga_records, step_records)

    summary_rows = pipeline.query(SagaQueries.SAGA_SUMMARY)
    latency_rows = pipeline.query(SagaQueries.STEP_LATENCY)

    pipeline.close()

Or as a context manager::

    with SagaAnalyticsPipeline() as pipeline:
        pipeline.load_from_records(sagas, steps)
        rows = pipeline.query(SagaQueries.SAGA_SUMMARY)
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore

try:
    import duckdb
except ImportError as exc:  # pragma: no cover - the extra is installed in tests
    msg = "DuckDB is required for sagaz analytics. Install with: pip install sagaz[analytics]"
    raise ImportError(msg) from exc

from sagaz.analytics._bronze import SagaBronzeProcessor
from sagaz.analytics._choreography import _ChoreographyLoaderMixin
from sagaz.analytics._quality import SAGA_STATUSES, STEP_OUTCOMES, PipelineStats
from sagaz.analytics._silver import _SilverLoaderMixin
from sagaz.analytics.sources import read_saga_log

__all__ = [
    "SAGA_STATUSES",
    "STEP_OUTCOMES",
    "PipelineStats",
    "SagaAnalyticsPipeline",
    "SagaBronzeProcessor",
]

logger = logging.getLogger(__name__)


MIGRATION_GUIDE = "docs/releases/migrating-to-3.0.md"


def _saga_log(source: object) -> SagaLogStore | None:
    """*source* if it is a saga log; a 2.x saga storage raises, naming the saga log."""
    from sagaz.core.storage.saga_log import SagaLogStore

    if source is None or isinstance(source, SagaLogStore):
        return source
    if callable(getattr(source, "export_all", None)) or hasattr(source, "saga"):
        msg = (
            f"SagaAnalyticsPipeline({type(source).__name__}): analytics over a saga storage "
            "was removed in 3.0, where a saga storage holds no saga runs. Pass the unified "
            "saga log (a SagaLogStore); `sagaz migrate unify` copies 2.x records onto it "
            f"(see {MIGRATION_GUIDE})"
        )
    else:
        msg = f"SagaAnalyticsPipeline reads a SagaLogStore, not {type(source).__name__}"
    raise TypeError(msg)


class SagaAnalyticsPipeline(_SilverLoaderMixin, _ChoreographyLoaderMixin):
    """
    Bronze → Silver → Gold analytics pipeline backed by DuckDB.

    Parameters
    ----------
    saga_log:
        The unified saga log (a ``SagaLogStore``) :meth:`run` reads. A 2.x saga
        storage raises ``TypeError``: it holds no saga runs since 3.0.
    duckdb_path:
        Path to a persistent DuckDB file.  Defaults to ``:memory:``.

    """

    def __init__(self, saga_log: object | None = None, *, duckdb_path: str = ":memory:") -> None:
        self._saga_log = _saga_log(saga_log)
        self._conn = duckdb.connect(duckdb_path)
        self._bronze = SagaBronzeProcessor(self._conn)
        self._initialised = False
        self._next_fact_id = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def __enter__(self) -> SagaAnalyticsPipeline:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        """Release the DuckDB connection."""
        try:
            self._conn.close()
        except Exception:
            # Closing is best effort: a connection already closed is fine.
            pass

    # ------------------------------------------------------------------
    # Bronze → Silver ingestion
    # ------------------------------------------------------------------

    def load_from_records(
        self,
        saga_records: list[dict[str, Any]],
        step_records: list[dict[str, Any]],
    ) -> PipelineStats:
        """
        Load raw OLTP records into Bronze and promote to Silver.

        Bronze normalisation is handled by :class:`SagaBronzeProcessor` via
        sqldim ``TransformPipeline`` expressions (DuckDB backend).  Silver
        validation then rejects any records that are still missing required
        fields after normalisation.

        Parameters
        ----------
        saga_records:
            List of dicts with keys: ``saga_id``, ``saga_name``, ``status``,
            optionally ``created_at``, ``updated_at``.
        step_records:
            List of dicts with keys: ``saga_id``, ``saga_name``, ``step_name``,
            ``outcome``, optionally ``action``, ``duration_ms``, ``attempt``,
            ``executed_at``.

        Returns
        -------
        PipelineStats
            Counts and quality-gate errors.
        """
        self._ensure_schema()
        stats = PipelineStats()

        clean_sagas = self._bronze.process_sagas(saga_records)
        clean_steps = self._bronze.process_executions(step_records)

        self._load_saga_records(stats, clean_sagas)
        self._load_step_records(stats, clean_steps)
        self._load_lifecycle_records(clean_sagas, clean_steps)

        logger.info(
            "Pipeline load: sagas=%d steps=%d facts=%d errors=%d",
            stats.sagas_loaded,
            stats.steps_loaded,
            stats.facts_loaded,
            len(stats.quality_errors),
        )
        return stats

    # ------------------------------------------------------------------
    # Saga log → Gold
    # ------------------------------------------------------------------

    async def run(self) -> PipelineStats:
        """Rebuild Silver and Gold from the saga log given to the constructor.

        Reads every transaction of the log (ADR-041) — the OLTP side is never
        written — and replaces previously loaded data, so calling ``run()`` again
        refreshes the analytics with the latest state. Orchestrated transactions go
        to the saga tables, choreographed ones to the choreography tables.
        """
        if self._saga_log is None:
            msg = "run() needs the saga log: SagaAnalyticsPipeline(saga_log)"
            raise ValueError(msg)
        sagas, steps, choreography = await read_saga_log(self._saga_log)
        self._reset()
        self._reset_choreography()
        stats = self.load_from_records(sagas, steps)
        stats.choreography_loaded = self.load_choreography_records(choreography)
        return stats

    # ------------------------------------------------------------------
    # Gold: query
    # ------------------------------------------------------------------

    def query(self, sql: str) -> list[dict[str, Any]]:
        """
        Execute a Gold-layer DuckDB query and return rows as dicts.

        Parameters
        ----------
        sql:
            A SQL string (typically from ``SagaQueries``).

        Returns
        -------
        list[dict]
            Each dict maps column name → value.
        """
        self._ensure_schema()
        self._ensure_choreography_schema()
        rel = self._conn.execute(sql)
        columns = [desc[0] for desc in rel.description]
        return [dict(zip(columns, row, strict=False)) for row in rel.fetchall()]
