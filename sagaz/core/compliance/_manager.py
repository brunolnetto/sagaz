"""Compliance configuration and the ComplianceManager facade."""

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

import sagaz.core._checks as _checks
from sagaz.core.compliance._access import AccessLevel, check_access, delete_user_data
from sagaz.core.compliance._audit import anonymize_context, create_audit_log
from sagaz.core.compliance._encryption import (
    compliance_keys,
    decrypt_context,
    encrypt_context,
    is_sensitive,
    simple_decrypt,
    simple_encrypt,
)

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces.snapshot import SnapshotStorage


_RETENTION_DAYS = 2555  # the default of the deprecated ComplianceConfig.retention_days


@dataclass
class ComplianceConfig:
    """Configuration for compliance features"""

    # Encryption: AES-256-GCM of the sensitive context values (#947). The key is
    # "<key-id>:<base64 32-byte key>" entries separated by commas; the first encrypts,
    # every one decrypts. Needs cryptography (pip install 'sagaz[encryption]').
    enable_encryption: bool = False
    encryption_key: str | None = None

    # GDPR
    enable_gdpr: bool = False
    #: Deprecated (#964) and ignored, removed in 3.0: nothing deletes data after it.
    #: Snapshots expire by ``ReplayConfig.retention_days``.
    retention_days: int = _RETENTION_DAYS

    # Access control
    enable_access_control: bool = False
    required_access_level: AccessLevel = AccessLevel.READ

    # Audit trail
    enable_audit_trail: bool = True
    log_all_operations: bool = True

    def __post_init__(self) -> None:
        """Refuse an invalid setting, naming the field (#730)."""
        _checks.number("ComplianceConfig.retention_days", self.retention_days, integer=True)
        if self.retention_days != _RETENTION_DAYS:
            import warnings

            warnings.warn(
                "ComplianceConfig.retention_days is deprecated, ignored, and will be removed in "
                "3.0: nothing deletes data after it. Snapshots expire by "
                "ReplayConfig.retention_days",
                DeprecationWarning,
                stacklevel=3,
            )
        if self.enable_encryption:
            if not self.encryption_key:
                msg = "ComplianceConfig.encryption_key is required when enable_encryption is True"
                raise ValueError(msg)
            compliance_keys(self.encryption_key)  # refuses a missing cryptography early


class ComplianceManager:
    """
    Manages compliance features for saga replay.

    Example:
        config = ComplianceConfig(
            enable_encryption=True,
            encryption_key=os.environ["COMPLIANCE_KEY"],  # "<key-id>:<base64 key>"
            enable_gdpr=True,
        )

        manager = ComplianceManager(config)

        # Encrypt sensitive data (AES-256-GCM)
        encrypted = manager.encrypt_context({"ssn": "123-45-6789"})

        # Decrypt for authorized use
        decrypted = manager.decrypt_context(encrypted)

        # GDPR: Delete all data for a user
        await manager.delete_user_data(user_id)
    """

    def __init__(self, config: ComplianceConfig) -> None:
        self.config = config

    def encrypt_context(self, context: dict) -> dict:
        """Encrypt sensitive context data."""
        if not self.config.enable_encryption:
            return context
        return encrypt_context(context, self.config.encryption_key)

    def decrypt_context(self, context: dict) -> dict:
        """Decrypt context data"""
        if not self.config.enable_encryption:
            return context
        return decrypt_context(context, self.config.encryption_key)

    def check_access(self, user_id: str, required_level: AccessLevel | None = None) -> bool:
        """Check if user has required access level."""
        return check_access(
            user_id,
            self.config.enable_access_control,
            required_level,
            self.config.required_access_level,
        )

    async def delete_user_data(
        self,
        user_id: str,
        snapshot_storage: "SnapshotStorage",
        reason: str = "GDPR right to be forgotten",
    ) -> int:
        """Delete all snapshots and replay history for a user (GDPR compliance)."""
        return await delete_user_data(user_id, snapshot_storage, self.config.enable_gdpr, reason)

    def create_audit_log(
        self, operation: str, user_id: str, saga_id: UUID, details: dict | None = None
    ) -> dict:
        """Create audit log entry for compliance."""
        return create_audit_log(
            operation,
            user_id,
            saga_id,
            self.config.enable_audit_trail,
            self.config.log_all_operations,
            details,
        )

    def anonymize_context(self, context: dict) -> dict:
        """Anonymize sensitive data in context (for GDPR/privacy)."""
        return anonymize_context(context)

    # Backward compatibility: expose private methods as is_sensitive, simple_encrypt, simple_decrypt
    # (the last two are XOR obfuscation, deprecated: see sagaz.core.compliance._encryption)
    def _is_sensitive(self, key: str) -> bool:
        """Backward compatible: determine if a context key contains sensitive data"""
        return is_sensitive(key)

    def _simple_encrypt(self, text: str) -> str:
        """Backward compatible: simple encryption"""
        return simple_encrypt(text, self.config.encryption_key)

    def _simple_decrypt(self, encrypted_hex: str) -> str:
        """Backward compatible: simple decryption"""
        return simple_decrypt(encrypted_hex, self.config.encryption_key)
