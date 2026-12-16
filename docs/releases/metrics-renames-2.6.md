# Metric renames in 2.6

Since 2.6.0 every metric is named `sagaz_*` (#572). Three groups were renamed:

| Before 2.6.0 | Since 2.6.0 |
|---|---|
| `outbox_*` (worker and optimistic publisher) | `sagaz_outbox_*` |
| `consumer_inbox_*` | `sagaz_inbox_*` |
| `saga_*` (`PrometheusMetrics`, default prefix) | `sagaz_saga_*` |

The old names are still emitted, alongside the new ones, while the environment
variable `SAGAZ_METRICS_OLD_NAMES` is on, which is the default. Move your dashboards and
alerts to the new names, then set `SAGAZ_METRICS_OLD_NAMES=0`. Version 3.0 removes the
old names and the variable. A `PrometheusMetrics` created with its own `prefix=` is not
affected.

Metrics added in 2.6.0 or later (`sagaz_saga_step_executions_total`,
`sagaz_saga_compensation_failures_total`, `sagaz_saga_started_total` and the signals of
the [metrics catalogue](../reference/metrics.md#signals-contract)) have no old name.

Up to 2.6.0 some alert rules had other names too: see
[Former names](../operations/alerting.md#former-names).
