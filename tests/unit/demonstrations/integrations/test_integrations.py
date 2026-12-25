"""Tests for integrations demonstrations."""

from __future__ import annotations

import time

import pytest

from sagaz.core.storage.saga_log import Coordination, LogWrite, Transaction
from sagaz.core.tenant import tenant_scope
from sagaz.demonstrations.integrations.multi_tenancy import main as demo

needs_encryption = pytest.mark.skipif(
    not demo.ENCRYPTION, reason="needs the cryptography package (sagaz[encryption])"
)


async def _executed(encryption: bool = True) -> demo.Deployment:
    deployment = demo.setup(encryption=encryption)
    await demo.execute(deployment)
    return deployment


class TestMultiTenancyDemo:
    @needs_encryption
    async def test_runs_fast_and_reports_isolation(self, capsys):
        started = time.perf_counter()
        await demo._run()
        assert time.perf_counter() - started < 0.5

        out = capsys.readouterr().out
        assert "acme/order-1001      completed" in out
        assert "globex/order-1001    rolled_back" in out
        assert "max_concurrent_sagas" in out
        assert "no data crossed, quotas enforced, data encrypted" in out

    @needs_encryption
    async def test_same_saga_id_two_tenants_are_isolated(self):
        deployment = await _executed()
        assert await demo.verify(deployment) == []
        with tenant_scope("acme"):
            acme = await deployment.log.get_transaction(demo.ORDER_ID)
        assert acme.context["card"] == demo.CARD  # the application sees plaintext

    async def test_without_encryption_the_rest_still_holds(self, capsys, monkeypatch):
        deployment = await _executed(encryption=False)
        assert deployment.log is deployment.plain
        assert await demo.verify(deployment) == []

        monkeypatch.setattr(demo, "ENCRYPTION", False)
        await demo._run()
        out = capsys.readouterr().out
        assert "install sagaz[encryption]" in out
        assert "data encrypted" not in out

    async def test_per_tenant_counts_come_from_one_system_scope_listing(self):
        deployment = await _executed(encryption=demo.ENCRYPTION)
        counts = await demo.per_tenant_counts(deployment.plain)
        assert {t: dict(c) for t, c in counts.items()} == {
            "acme": {"completed": 1},
            "globex": {"completed": 2, "rolled_back": 1},
        }

    @needs_encryption
    async def test_verify_flags_every_violation(self):
        deployment = demo.setup()  # nothing executed: every expectation fails
        leaked = Transaction(demo.ORDER_ID, "order", Coordination.ORCHESTRATED, initiator="x",
                             status="completed", context={"card": demo.CARD})  # fmt: skip
        await deployment.plain.write(LogWrite(transaction=leaked))  # the default tenant's, plain

        problems = await demo.verify(deployment)

        assert problems == [
            "acme does not see its own completed order",
            "globex does not see its own rolled-back order",
            "the default tenant can see a tenant's order",
            "acme's order is stored in plaintext",
            "globex's concurrency quota did not refuse exactly one saga",
            "unexpected per-tenant counts: {'default': Counter({'completed': 1})}",
        ]

    async def test_verify_without_encryption_skips_the_at_rest_check(self):
        deployment = demo.setup(encryption=False)
        problems = await demo.verify(deployment)
        assert "acme's order is stored in plaintext" not in problems
        assert "acme does not see its own completed order" in problems

    async def test_asking_for_encryption_without_cryptography_explains(self, monkeypatch):
        monkeypatch.setattr(demo, "ENCRYPTION", False)
        with pytest.raises(ImportError, match="sagaz\\[encryption\\]"):
            demo.setup(encryption=True)

    async def test_run_fails_loudly_when_verification_fails(self, monkeypatch, capsys):
        async def broken(deployment):
            return ["isolation broke"]

        monkeypatch.setattr(demo, "verify", broken)
        with pytest.raises(RuntimeError, match="tenant isolation did not hold"):
            await demo._run()
        assert "❌ isolation broke" in capsys.readouterr().out
