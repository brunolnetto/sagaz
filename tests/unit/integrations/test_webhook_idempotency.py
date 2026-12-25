"""The idempotency check the FastAPI, Flask and Django webhooks run before accepting."""

import pytest

from sagaz import Saga, action
from sagaz.core.triggers import trigger
from sagaz.core.triggers.registry import TriggerRegistry
from sagaz.integrations._webhook_responses import missing_idempotency_key


@pytest.fixture
def payment_trigger():
    TriggerRegistry.clear()

    class PaymentSaga(Saga):
        saga_name = "payment"

        @trigger(source="payment-events", idempotency_key="payment_id")
        def on_payment(self, payload):
            return payload

        @action("process")
        async def process(self, ctx):
            return {}

    yield PaymentSaga
    TriggerRegistry.clear()


class TestMissingIdempotencyKey:
    def test_a_payload_without_the_key_is_rejected(self, payment_trigger):
        body = missing_idempotency_key("payment-events", {"amount": 100})

        assert body == {
            "status": "rejected",
            "source": "payment-events",
            "error": "missing_idempotency_key",
            "message": "Required field 'payment_id' is missing from payload",
            "details": {
                "saga": "PaymentSaga",
                "required_field": "payment_id",
                "payload_keys": ["amount"],
            },
            "help": "Include 'payment_id' in your request payload to ensure idempotent processing",
        }

    def test_a_payload_with_the_key_is_accepted(self, payment_trigger):
        assert missing_idempotency_key("payment-events", {"payment_id": "p1"}) is None

    def test_a_payload_that_is_not_an_object_is_left_to_the_trigger(self, payment_trigger):
        assert missing_idempotency_key("payment-events", ["p1"]) is None

    def test_a_source_without_triggers_accepts_anything(self, payment_trigger):
        assert missing_idempotency_key("other-events", {}) is None


class TestFlaskWebhook:
    @pytest.fixture
    def client(self, payment_trigger):
        flask = pytest.importorskip("flask")
        from sagaz.integrations.flask import SagaFlask

        app = flask.Flask(__name__)
        SagaFlask(app).register_webhook_blueprint("/webhooks")
        with app.test_client() as client:
            yield client

    def test_a_missing_key_answers_400_before_accepting(self, client):
        response = client.post("/webhooks/payment-events", json={"amount": 100})

        assert response.status_code == 400
        assert response.get_json()["error"] == "missing_idempotency_key"

    def test_registering_the_blueprint_without_an_app_raises(self):
        pytest.importorskip("flask")
        from sagaz.integrations.flask import SagaFlask

        with pytest.raises(RuntimeError, match="has no app"):
            SagaFlask().register_webhook_blueprint()
