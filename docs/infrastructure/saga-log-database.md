# Saga log database

How the services of an organization share one database for the unified saga log, and
how database roles isolate them. The tables are listed in the
[saga log reference](../reference/saga-log.md); recording on the log is in
[Unified saga log](../library/state/unified-saga-log.md).

## Sharing one database between services

The log holds coordination state, not domain data, so the services of an organization
can share it, as they would share Temporal's or Camunda's database. Isolation comes
from database roles:

1. **The platform role** (the one sagaz migrations, coordinators and the tracker
   connect as) owns the schema. It creates the schema on first use, or when you run
   `sagaz migrate unify`.
2. **One role per service.** Grant it the service privileges and register it as its
   participant:

    ```python
    from sagaz.core.storage.saga_log import Participant
    from sagaz.core.storage.saga_log._pg_schema import service_role_grants

    await platform_conn.execute("CREATE ROLE svc_inventory LOGIN PASSWORD '...'")
    await platform_conn.execute(service_role_grants("svc_inventory"))
    await platform_log.register_participant(Participant("inventory", db_role="svc_inventory"))
    ```

3. The service connects as its role. Row-level security then:
    - lets it write only its own rows: activities and deliveries of `inventory`,
      events whose `source` is `inventory`, transactions it initiates, deadlines it
      owns;
    - keeps the log append-only: no `UPDATE` or `DELETE` on `saga_log_event`;
    - keeps the participant registry read-only.

Roles that are not registered as a participant, such as the platform, the tracker and
operators, are not restricted. Tenancy still applies to every role.

A service role cannot create the schema. If the platform has not created it yet, the
service's first query fails with a permission error.
