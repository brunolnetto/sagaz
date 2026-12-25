// The choreography guide was one page, /library/choreography/. It is now split by task
// (docs/library/choreography/). Its old anchors, still used by readers and external links,
// are sent to their new homes here: mkdocs-redirects maps pages, not anchors.
(function () {
  var moved = {
    "a-choreographed-order": "#write-the-participants",
    "without-a-subclass": "#write-a-participant-without-a-subclass",
    "waiting-for-several-events-joins": "#wait-for-several-events-joins",
    "what-travels-with-an-event": "../../reference/choreography-options/#the-event-envelope",
    "failure-and-compensation": "failures/",
    "retries-and-timeouts": "failures/#set-retries-and-timeouts",
    "compensation": "failures/#what-happens-when-a-handler-still-fails",
    "a-handler-still-running-when-its-transaction-is-compensated": "failures/#a-handler-still-running-when-its-transaction-is-compensated",
    "pivots": "pivots/#mark-a-pivot",
    "forward-recovery-after-a-pivot": "pivots/#recover-forward-after-a-pivot",
    "answering-a-stop": "pivots/#answer-a-stop",
    "delivery-guarantees": "services/#delivery-and-redelivery",
    "redelivery-on-redis-streams": "../../reference/choreography-options/#redis-streams-redelivery",
    "deadlines": "deadlines/",
    "a-participant-that-runs-a-saga": "#run-an-orchestrated-saga-as-a-participant",
    "event-time-deadlines-and-allowed-lateness": "deadlines/#measure-the-deadline-in-event-time",
    "the-deadline-policy-per-transaction-and-per-engine": "deadlines/#choose-the-policy-for-a-transaction-or-an-engine",
    "durable-participant-state-the-saga-log": "services/#keep-the-participants-state-on-a-saga-log",
    "retention-of-handled-deliveries": "services/#prune-handled-deliveries",
    "a-participant-as-a-fastapi-service": "services/#run-the-engine-with-a-fastapi-app",
    "who-a-participant-is": "services/#keep-a-participants-name",
    "tenants": "security/#check-each-events-tenant",
    "status-of-a-transaction": "status/",
    "a-tracker-with-a-saga-log-of-its-own": "status/#run-the-tracker-as-a-service-with-its-own-log",
    "diagram": "status/#draw-the-choreography",
    "a-protocol-shared-by-the-participants": "protocol/",
    "the-map-across-services": "status/#map-a-choreography-across-services",
    "signed-events": "security/#sign-events",
    "invalid-input-is-refused": "../../reference/choreography-options/#invalid-input",
    "metrics": "../../operations/choreography/#metrics"
  };
  if (!/\/library\/choreography\/(index\.html)?$/.test(window.location.pathname)) return;
  var target = moved[window.location.hash.slice(1)];
  if (target) window.location.replace(target);
})();
