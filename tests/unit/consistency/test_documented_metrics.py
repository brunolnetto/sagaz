"""docs/reference/metrics.md and the registered metrics agree (#943).

Every documented metric is registered with the documented labels and recorded
somewhere; every registered metric is documented.
"""

from __future__ import annotations

from tests.unit.consistency._inventory import (
    documented_metrics,
    is_emitted,
    registered_metrics,
)


def test_the_readers_find_what_they_look_for() -> None:
    registered = registered_metrics()
    assert len(registered) >= 50
    assert registered["sagaz_saga_execution_total"].labels == ("saga_name", "status")
    assert registered["sagaz_flow_transactions"].labels == ("coordination", "flow", "status")
    assert registered["sagaz_flow_report_errors_total"].collector
    assert is_emitted(registered["sagaz_event_store_events_total"])  # via a helper
    assert "sagaz_outbox_lag_seconds" in documented_metrics()


def test_every_documented_metric_is_registered() -> None:
    missing = sorted(set(documented_metrics()) - set(registered_metrics()))
    assert missing == [], "metrics.md documents metrics no code registers"


def test_every_registered_metric_is_documented() -> None:
    missing = sorted(set(registered_metrics()) - set(documented_metrics()))
    assert missing == [], "metrics registered in sagaz/ but absent from metrics.md"


def test_every_registered_metric_is_recorded_somewhere() -> None:
    silent = sorted(n for n, m in registered_metrics().items() if not is_emitted(m))
    assert silent == [], "metrics registered but never set, incremented or observed"


def test_documented_labels_match_the_registered_ones() -> None:
    registered = registered_metrics()
    wrong = {
        name: (labels, registered[name].labels)
        for name, labels in documented_metrics().items()
        if labels and name in registered and set(labels) != set(registered[name].labels)
    }
    assert wrong == {}, "metrics.md labels (left) differ from the code's (right)"


def test_a_metric_documented_without_labels_has_none() -> None:
    import re

    from tests.unit.consistency._inventory import METRICS_DOC

    unlabelled = set(
        re.findall(r"^\| `(sagaz_\w+)` \| \w+ \| none \|", METRICS_DOC.read_text(), re.M)
    )
    registered = registered_metrics()
    labelled = sorted(n for n in unlabelled if registered[n].labels)
    assert labelled == []
