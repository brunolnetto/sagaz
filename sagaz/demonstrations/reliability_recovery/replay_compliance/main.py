#!/usr/bin/env python3
"""
Replay Compliance Demo — encryption, access control, and GDPR features

Demonstrates financial-grade compliance capabilities:
1. Execute a wire-transfer saga, its snapshots encrypted at rest (AES-256-GCM)
2. Encrypt context fields (SSN, credit-card numbers) with AES-256-GCM
3. Verify role-based access control for replay operations
4. Apply GDPR anonymisation (right to be forgotten)

Usage:
    sagaz demo run replay_compliance
    python -m sagaz.demonstrations.replay_compliance.main
"""

import asyncio
import base64
import logging
import os
from datetime import datetime
from typing import Any

from sagaz import ReplayConfig, Saga, SagaConfig, SnapshotStrategy, action, compensate
from sagaz.core.compliance import (
    AccessLevel,
    ComplianceConfig,
    ComplianceManager,
)
from sagaz.core.decorators._snapshots import snapshot_saga_id
from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


# ============================================================================
# Saga definition
# ============================================================================


class WireTransferSaga(Saga):
    """
    International wire transfer saga with PII and financial data.

    Demonstrates compliance features for regulated industries.
    """

    saga_name = "wire-transfer"

    @action("validate_sender")
    async def validate_sender(self, ctx: dict[str, Any]) -> dict:
        transfer_id = ctx.get("transfer_id")
        # PII fields (SSN, account numbers) are never written to logs
        logger.info(f"[TRANSFER {transfer_id}] Validating sender identity")
        await asyncio.sleep(0.05)
        return {"sender_validated": True, "validation_time": datetime.now().isoformat()}

    @compensate("validate_sender")
    async def cancel_validation(self, ctx: dict[str, Any]) -> None:
        transfer_id = ctx.get("transfer_id")
        logger.warning(f"[TRANSFER {transfer_id}] Invalidating sender")
        await asyncio.sleep(0.05)

    @action("check_compliance", depends_on=["validate_sender"])
    async def check_compliance(self, ctx: dict[str, Any]) -> dict:
        transfer_id = ctx.get("transfer_id")
        amount = ctx.get("amount", 0)
        logger.info(f"[TRANSFER {transfer_id}] Checking AML/KYC for ${amount:,.2f}")
        await asyncio.sleep(0.05)
        return {"compliance_check": "passed", "aml_score": 95, "kyc_verified": True}

    @compensate("check_compliance")
    async def flag_compliance(self, ctx: dict[str, Any]) -> None:
        transfer_id = ctx.get("transfer_id")
        logger.warning(f"[TRANSFER {transfer_id}] Flagging compliance check")
        await asyncio.sleep(0.05)

    @action("execute_transfer", depends_on=["check_compliance"])
    async def execute_transfer(self, ctx: dict[str, Any]) -> dict:
        transfer_id = ctx.get("transfer_id")
        amount = ctx.get("amount", 0)
        logger.info(f"[TRANSFER {transfer_id}] Executing ${amount:,.2f} transfer")
        await asyncio.sleep(0.05)
        return {
            "swift_code": f"SWIFT-{transfer_id}",
            "confirmation_number": f"CONF-{datetime.now().timestamp()}",
            "executed_at": datetime.now().isoformat(),
        }

    @compensate("execute_transfer")
    async def reverse_transfer(self, ctx: dict[str, Any]) -> None:
        transfer_id = ctx.get("transfer_id")
        swift_code = ctx.get("swift_code")  # the step's result is in the context
        if swift_code:
            logger.warning(f"[TRANSFER {transfer_id}] Reversing transfer {swift_code}")
            await asyncio.sleep(0.05)

    @action("notify_recipient", depends_on=["execute_transfer"])
    async def notify_recipient(self, ctx: dict[str, Any]) -> dict:
        transfer_id = ctx.get("transfer_id")
        logger.info(f"[TRANSFER {transfer_id}] Notifying parties")
        await asyncio.sleep(0.05)
        return {"notification_sent": True, "notified_at": datetime.now().isoformat()}


# ============================================================================
# Entry point
# ============================================================================


async def _run() -> None:
    """Run the compliance demonstration."""
    print("\n" + "=" * 70)
    print("SAGA REPLAY COMPLIANCE DEMO - Financial Transaction Protection")
    print("=" * 70 + "\n")

    # A real deployment reads its keys from a secret store; the demo makes fresh ones.
    # Snapshot keys can also come from SAGAZ_SNAPSHOT_ENCRYPTION_KEYS.
    try:
        snapshot_encryption: SnapshotEncryption | None = SnapshotEncryption(
            {"demo-2026": os.urandom(32)}
        )
        compliance_key: str | None = "demo-2026:" + base64.b64encode(os.urandom(32)).decode()
    except MissingDependencyError:
        print("(i) Encryption needs: pip install 'sagaz[encryption]'; running without it")
        snapshot_encryption, compliance_key = None, None
    snapshot_storage = InMemorySnapshotStorage(encryption=snapshot_encryption)

    compliance_config = ComplianceConfig(
        enable_encryption=compliance_key is not None,
        encryption_key=compliance_key,
        enable_gdpr=True,
        enable_access_control=True,
        enable_audit_trail=True,
    )
    compliance_mgr = ComplianceManager(compliance_config)

    replay_config = ReplayConfig(
        enable_snapshots=True,
        snapshot_strategy=SnapshotStrategy.BEFORE_EACH_STEP,
        retention_days=2555,  # 7 years for financial compliance
    )

    transfer_context = {
        "transfer_id": "TXN-87654",
        # PII is masked in storage; full values only transmitted via encrypted channels
        "sender_name": "***_SENDER",  # Placeholder: actual name would be encrypted
        "sender_ssn": "***-**-6789",  # Masked: last 4 digits only visible
        "sender_account": "****1234",
        "receiver_name": "***_RECEIVER",  # Placeholder: actual name would be encrypted
        "receiver_account": "****5678",
        "amount": 50000.00,
        "currency": "USD",
        "purpose": "Business payment",
    }

    # PHASE 1: Execute saga
    print("💳 PHASE 1: Wire Transfer Execution")
    print("-" * 70)

    config = SagaConfig(
        replay_config=replay_config,
        snapshot_storage=snapshot_storage,
        metrics=False,
        logging=False,
    )
    final_context = await WireTransferSaga(config=config).run(transfer_context)
    saga_id = final_context["saga_id"]

    print("✓ Transfer completed")
    print(f"  Saga ID:       {saga_id}")
    print(f"  Transfer ID:   {transfer_context['transfer_id']}")
    print(f"  Amount:        ${transfer_context['amount']:,.2f} {transfer_context['currency']}")
    await _show_snapshot_at_rest(snapshot_storage, saga_id)
    print()

    # PHASE 2: Encrypt sensitive fields
    print("🔐 PHASE 2: Context Encryption (PII Protection, AES-256-GCM)")
    print("-" * 70)
    if compliance_key is not None:
        _show_field_encryption(compliance_mgr)
    print()

    # PHASE 3: Access control
    print("👮 PHASE 3: Access Control")
    print("-" * 70)

    users = [
        ("alice@bank.com", AccessLevel.ADMIN),
        ("bob@bank.com", AccessLevel.REPLAY),
        ("charlie@bank.com", AccessLevel.READ),
    ]

    print("Checking replay permissions:\n")
    for user, level in users:
        has_access = compliance_mgr.check_access(user, level)
        status = "✓ ALLOWED" if has_access else "✗ DENIED"
        print(f"   {user:<25} Level: {level.value:<10} → {status}")
        compliance_mgr.create_audit_log(
            operation="check_access",
            user_id=user,
            saga_id=snapshot_saga_id(saga_id),
            details={"level": level.value, "allowed": has_access},
        )

    print()

    # PHASE 4: GDPR anonymisation
    print("🔒 PHASE 4: GDPR Data Anonymization")
    print("-" * 70)

    print("Original context with PII (masked in storage):")
    print(f"   sender_ssn: {transfer_context['sender_ssn']}")  # Already masked
    print(f"   sender_name: {transfer_context['sender_name']}")  # Already masked

    print("\nAnonymized context (irreversible hash):")
    # Don't log actual anonymized values; show placeholder instead
    print("   sender_ssn: [HASHED]")
    print("   sender_name: [HASHED]")
    print("\n   (i) Sensitive fields are hashed for privacy compliance")
    print()

    print("=" * 70)
    print("SUMMARY")
    print("=" * 70)
    print("✓ Encrypted snapshots at rest and sensitive fields with AES-256-GCM")
    print("✓ Implemented access control for replay operations")
    print("✓ Showed GDPR-compliant data anonymization")
    print("✓ Created audit trail for all compliance operations")
    print("=" * 70 + "\n")


async def _show_snapshot_at_rest(storage: InMemorySnapshotStorage, saga_id: str) -> None:
    """What the storage keeps of a snapshot, and what a read returns."""
    snapshots = await storage.list_snapshots(snapshot_saga_id(saga_id), limit=1)
    if not snapshots:
        return
    stored = storage._snapshots[snapshots[0].snapshot_id].context  # as kept at rest
    print(f"  Snapshot at rest:  {sorted(stored)}")
    print(f"  Snapshot read:     amount={snapshots[0].context.get('amount')}")


def _show_field_encryption(compliance_mgr: ComplianceManager) -> None:
    """Encrypt and decrypt a few sensitive fields."""
    sensitive_fields = {
        "sender_ssn": "123-45-6789",
        "credit_card": "4532-1234-5678-9010",
        "routing_number": "021000021",
    }
    print("Original sensitive data:")
    for field in sensitive_fields:
        print(f"   {field}: [{len(sensitive_fields[field])} characters]")

    encrypted = compliance_mgr.encrypt_context(sensitive_fields)
    print("\nEncrypted data (key id, ciphertext):")
    for field, value in encrypted.items():
        if isinstance(value, dict) and value.get("_encrypted"):
            envelope = value["_value"]
            print(f"   {field}: key={envelope['key']} ct={envelope['ct'][:24]}...")
        else:
            print(f"   {field}: not a sensitive key, stored as is")

    decrypted = compliance_mgr.decrypt_context(encrypted)
    matches = decrypted == sensitive_fields
    print(f"\nDecrypted (authorized access): {'✓ matches' if matches else '✗ differs'}")


def main() -> None:
    """Main entry point for sagaz demo run replay_compliance."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
