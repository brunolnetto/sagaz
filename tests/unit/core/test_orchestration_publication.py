"""An orchestrated saga publishes the lifecycle events it selects, in its log writes.

#702 defines the selection (``Publication``); #703 queues each selected event's outbox
message in the same ``LogWrite`` as the saga-log transition that produced it.
"""

from __future__ import annotations

import pytest

from sagaz import Saga, action, compensate
from sagaz.core.config import SagaConfig
from sagaz.core.events import SagaCompleted, StepExecuted, StepFailed
from sagaz.core.exceptions import SagaFailedError, SagaPersistenceError
from sagaz.core.outbox.publication import Publication, identity_payload
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._redis_log import redis_log


def quiet(**kwargs) -> SagaConfig:
    return SagaConfig(metrics=False, logging=False, **kwargs)


# --- the selection (#702) ---------------------------------------------------------------


class TestSelection:
    def test_a_selected_event_gets_its_public_type(self):
        publication = Publication({"SagaCompleted": "order.placed"})
        assert publication.public_type(SagaCompleted(saga_id="s")) == "order.placed"

    def test_an_unselected_event_is_not_published(self):
        publication = Publication({"SagaCompleted": "order.placed"})
        event = StepExecuted(saga_id="s", step_name="charge")
        assert publication.public_type(event) is None
        assert publication.message(event, {}) is None

    def test_a_step_selector_wins_over_the_generic_one(self):
        publication = Publication(
            {"StepExecuted": "step.done", "StepExecuted:charge": "payment.charged"}
        )
        charged = StepExecuted(saga_id="s", step_name="charge")
        reserved = StepExecuted(saga_id="s", step_name="reserve")
        assert publication.public_type(charged) == "payment.charged"
        assert publication.public_type(reserved) == "step.done"

    def test_a_step_selector_selects_only_that_step(self):
        publication = Publication({"StepExecuted:charge": "payment.charged"})
        assert publication.public_type(StepExecuted(saga_id="s", step_name="reserve")) is None

    @pytest.mark.parametrize(
        ("events", "message"),
        [
            ({}, "at least one lifecycle event"),
            ({"SagaCompletd": "x"}, "did you mean 'SagaCompleted'"),
            ({"SagaCompleted:charge": "x"}, "is a saga event, it names no step"),
            ({"StepExecuted:": "x"}, "write the step after the colon"),
            ({"SagaCompleted": ""}, r"Publication.events\['SagaCompleted'\] must be a non-empty"),
            ({"": "x"}, "a Publication selector must be a non-empty"),
        ],
    )
    def test_an_invalid_selection_is_refused(self, events, message):
        with pytest.raises(ValueError, match=message):
            Publication(events)

    def test_events_must_be_a_mapping(self):
        with pytest.raises(TypeError, match="Publication.events must be a Mapping"):
            Publication([("SagaCompleted", "x")])  # type: ignore[arg-type]

    def test_payload_must_be_callable(self):
        with pytest.raises(ValueError, match="Publication.payload must be callable"):
            Publication({"SagaCompleted": "x"}, payload="nope")  # type: ignore[arg-type]


class TestMessage:
    def test_the_default_payload_carries_identity_only(self):
        event = StepFailed(
            saga_id="s-1",
            saga_name="order",
            tenant_id="acme",
            step_name="charge",
            error_type="ValueError",
            error_message="card 4242 declined",
        )
        message = Publication({"StepFailed": "payment.failed"}).message(event, {"card": "4242"})
        assert message is not None
        assert message.payload == identity_payload(event)
        assert message.payload["step_name"] == "charge"
        assert message.payload["error_type"] == "ValueError"
        assert "card 4242 declined" not in str(message.payload)  # no message, no context
        assert "card" not in message.payload

    def test_identity_ordering_and_tenant_metadata(self):
        event = SagaCompleted(saga_id="s-1", saga_name="order", tenant_id="acme")
        message = Publication({"SagaCompleted": "order.placed"}).message(event, {})
        assert message is not None
        assert (message.transaction_id, message.event_type) == ("s-1", "order.placed")
        assert message.log_event_id == event.event_id  # ties the row to the log event
        assert message.partition_key == "s-1"  # one saga's messages stay in order
        assert message.aggregate_type == "saga"
        assert message.payload["tenant_id"] == "acme"

    def test_a_payload_function_gets_the_event_and_a_read_only_context(self):
        seen = {}

        def payload(event, context):
            seen["context"] = context
            return {"order": context["order_id"], "saga": event.saga_id}

        publication = Publication({"SagaCompleted": "order.placed"}, payload=payload)
        message = publication.message(SagaCompleted(saga_id="s-1"), {"order_id": 7})
        assert message is not None
        assert message.payload == {"order": 7, "saga": "s-1"}
        with pytest.raises(TypeError):
            seen["context"]["order_id"] = 8

    def test_a_payload_function_must_return_a_mapping(self):
        publication = Publication({"SagaCompleted": "x"}, payload=lambda e, c: ["no"])
        with pytest.raises(TypeError, match="must return a mapping for SagaCompleted"):
            publication.message(SagaCompleted(saga_id="s"), {})


# --- queued in the log write (#703) ---------------------------------------------------


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = (
        redis_log() if request.param == "redis" else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield store
    await store.close()


def order_saga(log, publication, *, fail_charge=False):
    class OrderSaga(Saga):
        saga_name = "order"

        class Meta:
            storage_layout = "unified"
            saga_log = log
            publish = publication

        @action("reserve")
        async def reserve(self, ctx):
            return {"reservation": "r-1"}

        @compensate("reserve")
        async def release(self, ctx): ...

        @action("charge", depends_on=["reserve"], max_retries=0)
        async def charge(self, ctx):
            if fail_charge:
                msg = "card declined"
                raise ValueError(msg)
            return {"charge": "ch-1"}

    return OrderSaga(config=quiet())


async def published(log, saga_id):
    return sorted(
        await log.outbox_storage().get_events_by_saga(saga_id), key=lambda e: e.created_at
    )


class TestQueuedInTheLogWrite:
    async def test_only_the_selected_events_are_queued(self, log):
        publication = Publication(
            {"SagaCompleted": "order.placed", "StepExecuted:charge": "payment.charged"}
        )
        result = await order_saga(log, publication).run({"order_id": 1}, saga_id="s-1")
        rows = await published(log, result["saga_id"])
        assert [r.event_type for r in rows] == ["payment.charged", "order.placed"]
        assert {r.aggregate_type for r in rows} == {"saga"}

    async def test_each_row_points_at_its_log_event(self, log):
        publication = Publication({"SagaCompleted": "order.placed"})
        await order_saga(log, publication).run({}, saga_id="s-1")
        (row,) = await published(log, "s-1")
        completed = [e for e in await log.events("s-1") if e.event_type == "SagaCompleted"]
        assert row.headers["log_event_id"] == completed[0].event_id
        assert row.payload["lifecycle_event_id"] == completed[0].event_id
        assert row.partition_key == "s-1"

    async def test_a_rollback_publishes_what_the_policy_selects(self, log):
        publication = Publication(
            {"SagaCompleted": "order.placed", "SagaRolledBack": "order.cancelled"}
        )
        with pytest.raises(SagaFailedError):
            await order_saga(log, publication, fail_charge=True).run({}, saga_id="s-1")
        assert [r.event_type for r in await published(log, "s-1")] == ["order.cancelled"]

    async def test_the_payload_function_sees_the_accumulated_context(self, log):
        def payload(event, context):
            return {"reservation": context.get("reservation"), "charge": context.get("charge")}

        publication = Publication({"SagaCompleted": "order.placed"}, payload=payload)
        await order_saga(log, publication).run({"order_id": 1}, saga_id="s-1")
        (row,) = await published(log, "s-1")
        assert row.payload == {"reservation": "r-1", "charge": "ch-1"}

    async def test_without_a_publication_nothing_is_queued(self, log):
        class Plain(Saga):
            saga_name = "plain"

            class Meta:
                storage_layout = "unified"
                saga_log = log

            @action("a")
            async def a(self, ctx):
                return {}

        await Plain(config=quiet()).run({}, saga_id="s-1")
        assert await published(log, "s-1") == []

    async def test_a_failing_payload_function_fails_the_write_and_the_saga(self, log):
        def payload(event, context):
            msg = "mapping bug"
            raise RuntimeError(msg)

        publication = Publication({"StepExecuted:reserve": "stock.reserved"}, payload=payload)
        with pytest.raises(Exception, match="mapping bug"):
            await order_saga(log, publication).run({}, saga_id="s-1")
        assert await published(log, "s-1") == []  # the unified log is required (#688)


class TestConfiguration:
    def test_sagaconfig_takes_a_publication(self):
        publication = Publication({"SagaCompleted": "x"})
        assert quiet(publish=publication).publish is publication

    def test_sagaconfig_refuses_anything_else(self):
        with pytest.raises(TypeError, match="SagaConfig.publish must be a Publication"):
            quiet(publish={"SagaCompleted": "x"})

    async def test_the_classic_layout_refuses_a_publication(self):
        class Classic(Saga):
            saga_name = "classic"

            class Meta:
                publish = Publication({"SagaCompleted": "x"})

            @action("a")
            async def a(self, ctx):
                return {}

        with pytest.raises(ValueError, match="publish needs storage_layout='unified'"):
            await Classic(config=quiet()).run({})

    async def test_sagaconfig_publication_is_the_default_for_unified_sagas(self):
        log = InMemorySagaLogStore()

        class Unified(Saga):
            saga_name = "u"

            @action("a")
            async def a(self, ctx):
                return {}

        config = quiet(
            storage_layout="unified",
            saga_log=log,
            publish=Publication({"SagaCompleted": "u.done"}),
        )
        await Unified(config=config).run({}, saga_id="s-1")
        assert [r.event_type for r in await published(log, "s-1")] == ["u.done"]


class TestAtomicity:
    async def test_a_failed_write_commits_neither_the_transition_nor_its_message(
        self, tmp_path, monkeypatch
    ):
        """The outbox row is inserted, then the write fails: all of it rolls back."""
        from sagaz.core.storage.saga_log import sqlite as sqlite_log

        log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
        insert_outbox = sqlite_log._write_outbox

        async def outbox_then_fail(conn, tenant, batch):
            await insert_outbox(conn, tenant, batch)
            if batch.publish:
                msg = "disk full"
                raise OSError(msg)

        monkeypatch.setattr(sqlite_log, "_write_outbox", outbox_then_fail)
        publication = Publication({"SagaCompleted": "order.placed"})
        try:
            with pytest.raises(SagaPersistenceError, match="record SagaCompleted"):
                await order_saga(log, publication).run({}, saga_id="s-1")
            transaction = await log.get_transaction("s-1")
            assert transaction is not None
            assert transaction.status != "completed"  # the completing transition rolled back
            assert "SagaCompleted" not in [e.event_type for e in await log.events("s-1")]
            assert await published(log, "s-1") == []
        finally:
            await log.close()
