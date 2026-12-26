# Tenants and signed events

This guide shows how to check the tenant of each event, and how to sign events. Signed
events let only known participants decide a transaction's fate.

## Check each event's tenant

A participant handles an event in the tenant the event names, `Event.tenant_id`. With a
tenant registry, it checks that tenant first, as an orchestrated saga does
([Multi-tenancy](../orchestration/multi-tenancy.md#registry-and-quotas)):

```python
engine = ChoreographyEngine(bus, tenant_registry=registry)  # default: SagaConfig.tenant_registry
```

`begin()` raises for a tenant that is not registered, suspended or over its quota. A
delivered event for such a tenant is compensated, or waits for a slot.
[Tenants](../../reference/choreography-options.md#tenants) lists each case.

How the checks behave:

- **Before anything else.** `begin()` checks the tenant before it claims the
  correlation id or publishes. So you can retry a refused call with the same id.
- **Compensation always runs.** Compensation events are never refused nor queued, even
  for a tenant suspended meanwhile. So a transaction can always be undone.
- **What `max_concurrent_sagas` counts.** It counts the tenant's transactions that this
  process handles at once. All the deliveries of one transaction in a process share one
  slot, so nested in-process handlers cannot deadlock. Orchestrated sagas use the same
  slots, so one quota covers both styles.
- **Caps.** `max_retries` and `max_step_duration_seconds` cap handlers and
  compensations, as they cap orchestrated steps.

Without a registry, an event runs for the tenant it names, with no quotas.

A registry checks that a tenant exists and may run. It does not authenticate the
publisher. The bus's access control decides who may publish an event for a tenant.

## Sign events

Names and lineages are what each participant declares. Without signatures, anyone who
can publish on the bus can publish a `choreography.compensate` that undoes a
transaction, or events in another participant's name. You can restrict who publishes
with the broker's own access control. You can also sign events.

With `signing=`, each participant has an Ed25519 key, and every engine verifies what its
participants receive. Install the extra first: `pip install 'sagaz[signing]'`.

```python
from sagaz.choreography.signing import KeyRing, ParticipantKey, Signing

key = ParticipantKey.from_private_bytes("inventory", "inv-2026-12", secret_bytes)
trusted = KeyRing([orders_public, inventory_public, payments_public])  # PublicKey each
engine = ChoreographyEngine(bus, signing=Signing([key], trusted, verify="enforce"))
```

The engine signs each event with the key of the event's `source`, right before it
reaches the bus or the outbox relay. That covers what a participant emits or begins,
and the control events the engine publishes for it.

Roll signing out in two steps:

1. Deploy `verify="report"`, the default, service by service. It logs and counts an
   event that fails verification, and handles it anyway.
2. Once every service signs, switch to `verify="enforce"`. It refuses an event that
   fails: the event is neither handled nor claimed.

By default the engine verifies only the control events that decide a transaction's
fate. `scope="all"` verifies every event. Failures are counted in
`sagaz_choreography_events_unverified_total`, with a `reason`.

Manage the keys with the `KeyRing`:

- It trusts public keys by participant and key id.
- Several keys of one participant are valid at once, so a rotation can overlap.
- `ring.revoke(key_id)` refuses a key for good.
- With `registry=`, each manifest carries its participant's public key.
  `KeyRing.from_manifests(await registry.manifests("checkout"))` builds a ring from the
  map. Trust then follows who can write the registry's storage.

Signatures do not stop a participant from lying about its own lineage, and they do not
encrypt events. [Signed events](../../reference/choreography-options.md#signed-events)
lists what is signed, what is verified and the failure reasons.
