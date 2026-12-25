# ADR-018: Saga Versioning & Schema Evolution

## Status

**Accepted** | Date: 2025-01-01 | Implemented: 2026-11-13 | Target: v1.9.0 | PR: #81

## Dependencies

**Prerequisites**:
- ADR-024: Saga Replay (optional - replay across versions)

**Synergies**:
- Blue-green deployments
- Zero-downtime version upgrades

**Roadmap**: **Phase 4 (v2.0.0)** - Enterprise production feature

## Context

In production systems, sagas evolve over time:
- **New steps** added (e.g., fraud detection in payment saga)
- **Steps removed** (e.g., deprecated notification service)
- **Context schema changes** (e.g., add `customer_tier` field)
- **Compensation logic updates** (e.g., new refund API)

### The Problem

**Without versioning:**

```python
# v1 - Running in production
class OrderSaga(Saga):
    @action("reserve_inventory")
    async def reserve(self, ctx):
        return {"reserved": ctx["quantity"]}
    
    @action("charge_payment")
    async def charge(self, ctx):
        return await payment.charge(ctx["amount"])

# v2 - Deploy new version
class OrderSaga(Saga):
    @action("validate_fraud")  # NEW STEP
    async def validate_fraud(self, ctx):
        return await fraud.check(ctx["user_id"])
    
    @action("reserve_inventory", depends_on=["validate_fraud"])
    async def reserve(self, ctx):
        return {"reserved": ctx["quantity"]}
    
    @action("charge_payment")
    async def charge(self, ctx):
        # NEW FIELD REQUIRED
        return await payment.charge(ctx["amount"], ctx["customer_tier"])
```

**What happens to in-flight sagas?**

| Scenario | Problem |
|----------|---------|
| v1 saga at "reserve_inventory" | Replaying fails - no "validate_fraud" step |
| v1 saga context missing "customer_tier" | KeyError in v2 code |
| Rollback v2 to v1 | Can't handle v2 sagas in database |
| Blue-green deployment | Two versions running simultaneously |

## Decision

Implement **Saga Versioning & Schema Evolution** with semantic versioning and migration strategies.

### Core Concepts

#### 1. Semantic Versioning

```python
class OrderSaga(Saga):
    saga_name = "order-processing"
    version = "2.1.0"  # MAJOR.MINOR.PATCH
    
    # MAJOR: Breaking changes (new required steps, removed steps)
    # MINOR: Backward-compatible additions (new optional steps)
    # PATCH: Bug fixes in compensation logic
```

#### 2. Version Registry

```python
# saga_versions table
CREATE TABLE saga_versions (
    saga_name        VARCHAR(255) NOT NULL,
    version          VARCHAR(20) NOT NULL,
    schema           JSONB NOT NULL,        -- Context schema
    step_names       JSONB NOT NULL,        -- Array of steps
    deployed_at      TIMESTAMPTZ NOT NULL,
    deprecated_at    TIMESTAMPTZ,           -- When marked deprecated
    removed_at       TIMESTAMPTZ,           -- When removed from codebase
    
    PRIMARY KEY (saga_name, version)
);

-- Track running sagas by version
CREATE TABLE saga_instances (
    saga_id          UUID PRIMARY KEY,
    saga_name        VARCHAR(255) NOT NULL,
    version          VARCHAR(20) NOT NULL,
    status           VARCHAR(50) NOT NULL,
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    
    FOREIGN KEY (saga_name, version) 
        REFERENCES saga_versions(saga_name, version)
);
```

#### 3. Schema Migration

```python
class OrderSagaV2(Saga):
    saga_name = "order-processing"
    version = "2.0.0"
    
    @classmethod
    def migrate_from_v1(cls, v1_context: dict) -> dict:
        """Migrate v1 context to v2 schema."""
        return {
            **v1_context,
            "customer_tier": v1_context.get("customer_tier", "standard"),  # Default
            "fraud_check_required": True  # New field
        }
    
    @action("validate_fraud")
    async def validate_fraud(self, ctx):
        if not ctx.get("fraud_check_required"):
            return {"fraud_score": 0}  # Skip for migrated v1 sagas
        return await fraud.check(ctx["user_id"])
```

## Architecture

### Version Resolution Flow

```
┌─────────────────────────────────────────────────────────────┐
│                    SAGA EXECUTION REQUEST                    │
│                                                              │
│  1. Determine version (new saga vs. resuming)               │
│  2. Load appropriate saga class                             │
│  3. Apply migrations if needed                              │
│  4. Execute with version-specific logic                     │
│                                                              │
│  ┌───────────────┐     ┌────────────────┐     ┌─────────┐  │
│  │   Version     │ ──► │   Migration    │ ──► │  Saga   │  │
│  │   Resolver    │     │   Engine       │     │ Executor│  │
│  └───────────────┘     └────────────────┘     └─────────┘  │
│         │                     │                     │       │
│         ▼                     ▼                     ▼       │
│  saga_versions         migrations.py         OrderSagaV2   │
└─────────────────────────────────────────────────────────────┘
```

### Version Resolver Implementation

```python
class SagaVersionResolver:
    """Resolve and load appropriate saga version."""
    
    async def resolve_version(
        self,
        saga_name: str,
        saga_id: str | None = None
    ) -> tuple[type[Saga], str]:
        """
        Resolve which saga version to use.
        
        For new sagas: use latest version
        For existing sagas: use version from saga_instances
        """
        if saga_id:
            # Resuming existing saga - use original version
            instance = await self.storage.get_saga_instance(saga_id)
            version = instance.version
        else:
            # New saga - use latest version
            version = await self.storage.get_latest_version(saga_name)
        
        # Load saga class
        saga_class = self._load_saga_class(saga_name, version)
        return saga_class, version
    
    def _load_saga_class(
        self,
        saga_name: str,
        version: str
    ) -> type[Saga]:
        """
        Load saga class for specific version.
        
        Supports:
        1. Version-specific classes (OrderSagaV1, OrderSagaV2)
        2. Version registry (plugin system)
        3. Backward compatibility shims
        """
        # Try version-specific class
        class_name = f"{saga_name.title().replace('-', '')}V{version.replace('.', '_')}"
        if class_name in self.registry:
            return self.registry[class_name]
        
        # Try latest with compatibility mode
        latest_class = self.registry.get(saga_name)
        if latest_class and self._is_compatible(latest_class.version, version):
            return latest_class
        
        raise SagaVersionNotFound(saga_name, version)
```

### Migration Engine

```python
class MigrationEngine:
    """Handle context schema migrations between versions."""
    
    def __init__(self):
        self.migrations: dict[str, dict[str, Callable]] = {}
    
    def register_migration(
        self,
        saga_name: str,
        from_version: str,
        to_version: str,
        migrate_fn: Callable[[dict], dict]
    ):
        """Register a migration function."""
        key = f"{saga_name}:{from_version}:{to_version}"
        self.migrations[key] = migrate_fn
    
    async def migrate_context(
        self,
        saga_name: str,
        from_version: str,
        to_version: str,
        context: dict
    ) -> dict:
        """
        Migrate context from one version to another.
        
        Handles multi-hop migrations: v1 → v1.1 → v2.0
        """
        if from_version == to_version:
            return context  # No migration needed
        
        # Find migration path
        path = self._find_migration_path(saga_name, from_version, to_version)
        
        # Apply migrations in sequence
        migrated = context
        for step in path:
            migrate_fn = self.migrations[step]
            migrated = migrate_fn(migrated)
        
        return migrated
    
    def _find_migration_path(
        self,
        saga_name: str,
        from_ver: str,
        to_ver: str
    ) -> list[str]:
        """Find shortest migration path using BFS."""
        # Graph search algorithm to find v1→v1.1→v2 path
        # Returns list of migration keys to apply
        pass
```

## Deployment Strategies

### Strategy 1: Blue-Green with Version Pinning

```python
# Blue deployment (v1)
saga = OrderSagaV1()
await saga.run(context)

# Green deployment (v2)
saga = OrderSagaV2()
await saga.run(context)

# Both versions coexist during switchover
# Version resolver ensures continuity
```

**Workflow:**
1. Deploy v2 alongside v1 (both running)
2. New sagas use v2, existing sagas use v1
3. Wait for all v1 sagas to complete
4. Remove v1 deployment

**Duration:** Minutes to hours (depends on saga duration)

### Strategy 2: Rolling Deployment with Backward Compatibility

```python
class OrderSaga(Saga):
    saga_name = "order-processing"
    version = "2.0.0"
    backward_compatible_with = ["1.9.0", "1.8.0"]
    
    @action("validate_fraud")
    async def validate_fraud(self, ctx):
        # Gracefully handle missing field from v1
        if "customer_tier" not in ctx:
            ctx["customer_tier"] = "standard"
        return await fraud.check(ctx)
```

**Workflow:**
1. Deploy v2 with backward compatibility
2. v2 can handle v1 sagas
3. Gradual pod replacement
4. No downtime

**Duration:** Seconds (standard rolling update)

### Strategy 3: In-Place Migration

```python
# Run migration job
migration = SagaMigration(
    saga_name="order-processing",
    from_version="1.0.0",
    to_version="2.0.0"
)

# Migrate all in-flight sagas
migrated_count = await migration.migrate_all(dry_run=False)
print(f"Migrated {migrated_count} sagas")

# Deploy v2
# All sagas now v2-compatible
```

**Workflow:**
1. Pause saga execution
2. Run migration script
3. Deploy v2
4. Resume execution

**Duration:** Minutes (migration + deploy)

## Alternatives Considered

### Alternative 1: No Versioning (Always Latest)

Force all sagas to use latest code.

**Pros:**
- Simple, no version tracking

**Cons:**
- Breaking changes break in-flight sagas
- Can't do blue-green deployments
- Rollbacks impossible

**Decision:** Rejected - too risky.

### Alternative 2: Version per Saga Instance

Each saga tracks its own version independently.

**Pros:**
- Fine-grained control

**Cons:**
- Complex - saga code must handle all versions
- No deprecation path

**Decision:** Rejected - too complex.

### Alternative 3: Copy-Paste Versioning

Duplicate entire saga class for each version.

**Pros:**
- Clear separation

**Cons:**
- Code duplication
- No migration support
- Maintenance nightmare

**Decision:** Rejected - doesn't scale.

## Consequences

### Positive

1. **Zero-Downtime Deployments** - Blue-green with version coexistence
2. **Safe Rollbacks** - Revert to previous version without data loss
3. **Schema Evolution** - Add/remove fields safely
4. **Gradual Migration** - Migrate sagas at own pace
5. **Audit Trail** - Track which version processed each saga

### Negative

1. **Complexity** - Version resolution adds system complexity
2. **Storage Overhead** - Store version metadata
3. **Migration Effort** - Writing migration functions takes time
4. **Testing Burden** - Test multiple versions simultaneously

### Mitigations

| Risk | Mitigation |
|------|------------|
| Version explosion | Deprecation policy (remove after 90 days) |
| Migration bugs | Dry-run mode, automated testing |
| Complexity | Good tooling and documentation |
| Storage overhead | Archive old versions |

## Best Practices

### Versioning Guidelines

```python
# ✅ GOOD: Semantic versioning
class OrderSaga(Saga):
    version = "2.1.0"  # Clear, parseable

# ❌ BAD: Ambiguous versioning
class OrderSaga(Saga):
    version = "v2-final"  # Can't compare
```

### Migration Guidelines

```python
# ✅ GOOD: Explicit default values
def migrate(ctx: dict) -> dict:
    return {
        **ctx,
        "new_field": ctx.get("new_field", "default_value")
    }

# ❌ BAD: Assume field exists
def migrate(ctx: dict) -> dict:
    return {
        **ctx,
        "new_field": ctx["old_field"]  # KeyError if missing
    }
```

### Deprecation Policy

```python
class OrderSaga(Saga):
    version = "2.0.0"
    
    @action("old_step")
    @deprecated(
        since="2.0.0",
        remove_in="3.0.0",
        alternative="new_step",
        reason="Performance improvement"
    )
    async def old_step(self, ctx):
        warnings.warn("old_step deprecated, use new_step")
        return await self.new_step(ctx)
```

## References

### Standards

- [Semantic Versioning 2.0.0](https://semver.org/)
- [API Versioning Best Practices](https://www.baeldung.com/rest-versioning)

## Implementation notes (v1.9.0)

- **Package**: `sagaz.versioning` — `Version` (frozen, ordered), `SagaVersion`,
  `SagaVersionRegistry`, `MigrationEngine`, `SagaVersionResolver`.
- **Runtime validation**: `SagaVersionedMixin` (placed before `Saga`) resolves the
  pinned `saga_version`, or the latest non-deprecated one, from `version_registry`
  and validates the initial context before any step runs, raising
  `SagaVersionSchemaError` with every violation. A schema is either a mapping of
  field → type descriptor (`str`, `int`, `float`, `bool`, `dict`, `list`, `any`;
  suffix `?` = optional) or a Pydantic model class (duck-typed on
  `model_validate`, so Pydantic remains optional).
- **Persistent registry**: `SagaVersionRegistry(storage)` with `await save()` /
  `await load()` (or `from_storage()`) persists registrations through any
  `SagaStorage` as records under the reserved saga name `__sagaz_versions__`
  instead of the dedicated `saga_versions` table sketched above. They therefore
  travel with `sagaz migrate`; analytics skips them. Model schemas are stored by
  import path.

## Changelog

| Date | Change |
|------|--------|
| 2025-01-01 | Initial proposal |
| 2026-11-13 | Implemented: runtime validation and persistent registry (#112) |

---

*Proposed 2025-01-01*
