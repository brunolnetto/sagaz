# Pivots

A pivot is a step that cannot be undone. This page collects what the documentation says
about pivots; how to declare one is in
[Pivots and forward recovery](../library/orchestration/pivots-and-forward-recovery.md).

## The established idea

In distributed saga patterns, certain steps represent "points of no return" — once executed, they cannot be fully undone through traditional compensation. These **pivot steps** (also called irreversible or commitment steps) fundamentally change how a saga handles failures and recovery.

### What Makes a Step Irreversible?

**Examples of pivot steps:**

1. **Payment Charges** - Can only refund (new transaction), not truly undo the original charge
2. **External API Calls** - Third-party systems with side effects (emails sent, SMS delivered)
3. **Physical Actions** - Real-world effects (drone takeoff, security system armed, manufacturing process started)
4. **Compliance Events** - Audit trail creation, regulatory notifications that cannot be retracted
5. **Blockchain Transactions** - Immutable ledger entries
6. **Time-sensitive Actions** - Market orders executed, booking confirmations sent

**Key characteristic:** The compensation is **semantic** (business-level correction) rather than **mechanical** (exact reversal).

## How Sagaz applies it

Some steps cannot be undone: a payment captured, a parcel handed to a carrier, a message
sent. Such a step is a **pivot**. Before it, a failed saga rolls back. After it, the saga
can only move forward.

Once a pivot completes, it is not compensated, and neither are the steps it depended on:
they are *tainted*, because undoing them would contradict a payment that
stands.

A step that fails after a pivot ends the saga `partially_committed`, with the untainted
steps undone, or, with a forward recovery handler, stops it in `forward_recovery` until a
person resumes or resolves it
([Recovering forward](../library/orchestration/pivots-and-forward-recovery.md#recovering-forward)).
Since 2.9.0 a handler can also stop a saga before its pivot, for an input a person can fix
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

**Pivots in series** are always safe to reason about: everything up to the last pivot
that completed stays.

### In a choreography

Once a pivot handler completes, a later failure no longer undoes what led to it:

1. The participant publishes `choreography.pivoted` when the handler emits its result,
   or returns. That is before anything the pivot causes.
2. Every participant receives it and remembers it. The notice's `lineage` names every
   action the pivot descends from: which participant handled which event.
3. A later `choreography.compensate` leaves those actions done: the pivot's
   **ancestors**, exactly as in an orchestrated saga. Everything else is undone as
   usual: what followed the pivot, and a branch beside it, even one that handled the
   same event as the pivot. The pivot's own action is never compensated, even if it
   has a `@compensate` method.
4. Each `choreography.compensated` report lists what was kept (`kept`), next to `undone`
   and `failed`, and the tracker reports the transaction as `partially_committed`.

A participant can also stop after a pivot and wait for a person, as an orchestrated saga
does ([Forward recovery after a pivot](../library/choreography/pivots.md#recover-forward-after-a-pivot)).

## Limitations

**Pivots in parallel branches** follow the same rule, but its outcome depends on timing.
Take a saga that charges a card and reserves an account side by side, both pivots. If the
reservation fails an instant *before* the charge completes, everything is rolled back.
An instant *after*, the card is charged and stays charged, without the account. sagaz
warns when it sees such a saga.

- **The notice must arrive before the request to compensate.** It is published before
  anything the pivot causes, so a bus that delivers a transaction's events in order
  keeps the rule. A request to compensate that was already under way when the pivot
  completed (another branch failed at the same moment, or a deadline expired) may have
  undone an earlier action already: nothing coordinates the participants. Give the
  pivot's transaction a deadline that leaves it time to finish.

## Literature

- H. Garcia-Molina, K. Salem (1987): "Sagas" - Introduced concept of compensating transactions.
