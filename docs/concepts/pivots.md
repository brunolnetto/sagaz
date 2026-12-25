# Pivots

A pivot is a step that cannot be undone. This page explains why pivots change how a saga
recovers; how to declare one is in
[Pivots and forward recovery](../library/orchestration/pivots-and-forward-recovery.md).

## The established idea

Some steps of a saga are points of no return: once they run, no compensation can undo
them exactly. These **pivot steps** are also called irreversible or commitment steps.
They change how a saga handles a failure.

Typical pivots:

1. **Payment charges.** A refund is a new transaction; it does not undo the charge.
2. **Calls to external systems** with side effects, such as an email or an SMS sent.
3. **Physical actions**, such as a drone taking off, an alarm armed or a production run
   started.
4. **Compliance events**, such as an audit record or a regulatory notice, which cannot be
   retracted.
5. **Blockchain transactions**, which are immutable ledger entries.
6. **Time-sensitive actions**, such as a market order executed or a booking confirmed.

What these steps share: their compensation is **semantic**, a correction at the business
level, not **mechanical**, an exact reversal.

## How Sagaz applies it

Before a pivot, a failed saga rolls back. After it, the saga can only move forward.

A completed pivot is not compensated, and neither are the steps it depended on. Those
steps are *tainted*: undoing them would contradict a payment that stands.

A step that fails after a pivot does one of two things:

- it ends the saga `partially_committed`, with the untainted steps undone;
- with a forward recovery handler, it stops the saga in `forward_recovery` until a person
  resumes or resolves it
  ([Recovering forward](../library/orchestration/pivots-and-forward-recovery.md#recovering-forward)).

A handler can also stop a saga before its pivot, for an input a person can fix
([Waiting for a person before a pivot](../library/orchestration/pivots-and-forward-recovery.md#waiting-for-a-person-before-a-pivot)).

### Several pivots

A saga may have more than one pivot. One rule covers every arrangement:

> A step stays done if it is a completed pivot, or a step a completed pivot depends on,
> directly or not. Everything else that ran is undone.

| Arrangement | Fails at | Undone | Kept |
|---|---|---|---|
| In series: `a → P1 → b → P2 → c → d` | `d` | `c` | `a`, `P1`, `b`, `P2` |
| In series, between the pivots: `a → P1 → b → c → P2` | `c` | `b` | `a`, `P1` |
| Parallel branches, both pivots done, the step that joins them fails | the join | nothing | everything |
| Parallel branches, one pivot done, the other branch fails before its own | the other branch | that branch, and the steps after `P1` | the shared root, and `P1`'s branch up to it |

**Pivots in series** are always easy to reason about: everything up to the last pivot
that completed stays.

### In a choreography

Once a pivot handler completes, a later failure no longer undoes what led to it:

1. The participant publishes `choreography.pivoted` when the handler emits its result,
   or returns. That is before anything the pivot causes.
2. Every participant receives the notice and remembers it. The notice's `lineage` names
   every action the pivot descends from: which participant handled which event.
3. A later `choreography.compensate` leaves those actions done. They are the pivot's
   **ancestors**, exactly as in an orchestrated saga. Everything else is undone as usual:
   what followed the pivot, and a branch beside it, even one that handled the same event.
   The pivot's own action is never compensated, even if it has a `@compensate` method.
4. Each `choreography.compensated` report lists what was kept (`kept`), next to `undone`
   and `failed`. The tracker reports the transaction as `partially_committed`.

A participant can also stop after a pivot and wait for a person, as an orchestrated saga
does ([Recover forward after a pivot](../library/choreography/pivots.md#recover-forward-after-a-pivot)).

## Limitations

- **Pivots in parallel branches** follow the same rule, but the outcome depends on
  timing. Take a saga that charges a card and reserves an account side by side, both
  pivots. If the reservation fails an instant *before* the charge completes, everything
  is rolled back. An instant *after*, the card stays charged, without the account. Sagaz
  warns when it sees such a saga.
- **In a choreography, the notice must arrive before the request to compensate.** The
  notice is published before anything the pivot causes. So a bus that delivers a
  transaction's events in order keeps the rule. A request to compensate may already be
  under way when the pivot completes: another branch failed at the same moment, or a
  deadline expired. That request may have undone an earlier action already, because
  nothing coordinates the participants. Give the pivot's transaction a deadline that
  leaves it time to finish.

## Literature

- H. Garcia-Molina and K. Salem, *Sagas* (1987): compensating transactions.
- [ADR-023](../architecture/adr/adr-023-pivot-irreversible-steps.md): the design of pivots
  and taint propagation in Sagaz.
