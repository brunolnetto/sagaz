# ADR-017: Chaos Engineering Automation

## Status

**Accepted** | Date: 2025-01-01 | Implemented: 2026-04-08 | Target: v1.4.0 | PR: #79

## Dependencies

**Prerequisites**: None (independent feature)

**Synergies**:
- ADR-019: Dry Run Mode (complement testing strategies)
- ADR-020: Multi-Tenancy (tenant-specific chaos testing)
- ADR-023: Pivot Steps (test forward recovery)

**Roadmap**: **Phase 3 (v1.4.0)** - Testing and reliability tool

## Context

Distributed systems fail in unpredictable ways. Saga compensations only trigger when steps fail, making compensation logic the **least-tested path** in production code.

### Current Testing Challenges

| Problem | Impact |
|---------|--------|
| Compensation logic rarely tested | Bugs discovered in production |
| Hard to reproduce transient failures | Can't verify retry logic works |
| No systematic resilience validation | Unknown failure modes |
| Manual failure injection is tedious | Engineers skip testing |

## Decision

Implement **Chaos Engineering Automation** with the `ChaosMonkey` class for systematic failure injection during saga testing.

### Core Concept

```python
from sagaz.testing import ChaosMonkey

# Configure chaos experiments
chaos = ChaosMonkey(
    failure_rate=0.1,          # 10% of steps fail randomly
    timeout_probability=0.05,   # 5% of steps timeout
    latency_range=(100, 5000),  # Add 100-5000ms delay
    target_steps=["charge_payment", "reserve_inventory"]
)

# Run saga with chaos
saga = OrderSaga(config=saga_config, chaos=chaos)
result = await saga.run(context)

# Verify compensation executed correctly
assert saga.status == SagaStatus.ROLLED_BACK
assert inventory.check_released(order_id)
```

## Architecture

### ChaosMonkey Class Design

```
┌─────────────────────────────────────────────────────────────┐
│                       CHAOS MONKEY                           │
│                                                              │
│  ┌────────────────┐  ┌────────────────┐  ┌──────────────┐  │
│  │  Fault Types   │  │  Scheduling    │  │   Metrics    │  │
│  │                │  │                │  │              │  │
│  │ • Failure      │  │ • Random       │  │ • Injected   │  │
│  │ • Timeout      │  │ • Targeted     │  │ • Recovered  │  │
│  │ • Latency      │  │ • Rate-limited │  │ • Failed     │  │
│  │ • Exception    │  │                │  │              │  │
│  └────────────────┘  └────────────────┘  └──────────────┘  │
│          │                   │                    │         │
│          └───────────────────┴────────────────────┘         │
│                              ▼                               │
│                    ┌──────────────────┐                     │
│                    │  Saga Execution  │                     │
│                    │  (intercepted)   │                     │
│                    └──────────────────┘                     │
└─────────────────────────────────────────────────────────────┘
```

### Fault Injection Modes

#### 1. Random Failure

```python
chaos = ChaosMonkey(
    mode="random_failure",
    failure_rate=0.2,  # 20% of steps fail
    exception_types=[
        TimeoutError,
        ConnectionError,
        ValueError("Simulated validation error")
    ]
)
```

#### 2. Targeted Step Failure

```python
chaos = ChaosMonkey(
    mode="targeted",
    targets=[
        ("charge_payment", 0.5),      # 50% failure rate
        ("reserve_inventory", 0.3)     # 30% failure rate
    ]
)
```

#### 3. Latency Injection

```python
chaos = ChaosMonkey(
    mode="latency",
    latency_range=(500, 3000),  # 500ms to 3s delay
    affect_steps=["external_api_*"]  # Pattern matching
)
```

#### 4. Timeout Simulation

```python
chaos = ChaosMonkey(
    mode="timeout",
    timeout_probability=0.1,   # 10% of steps timeout
    timeout_duration=30.0       # Exceed 30s step timeout
)
```

#### 5. Resource Exhaustion

```python
chaos = ChaosMonkey(
    mode="resource",
    memory_leak_rate_mb=10,     # Leak 10MB per step
    cpu_spike_probability=0.05   # 5% chance of CPU spike
)
```

### Implementation

```python
class ChaosMonkey:
    """
    Systematic failure injection for saga resilience testing.
    
    Inspired by Netflix Chaos Monkey and Gremlin.
    """
    
    def __init__(
        self,
        failure_rate: float = 0.0,
        timeout_probability: float = 0.0,
        latency_range: tuple[int, int] | None = None,
        target_steps: list[str] | None = None,
        exception_types: list[type[Exception]] | None = None,
        seed: int | None = None,  # For reproducible chaos
    ):
        self.failure_rate = failure_rate
        self.timeout_probability = timeout_probability
        self.latency_range = latency_range
        self.target_steps = target_steps or []
        self.exception_types = exception_types or [RuntimeError]
        self.random = random.Random(seed)
        
        # Metrics
        self.injections: dict[str, int] = defaultdict(int)
        self.recoveries: dict[str, int] = defaultdict(int)
    
    async def intercept_step(
        self,
        step_name: str,
        action: Callable,
        ctx: SagaContext
    ) -> Any:
        """
        Intercept step execution and inject faults.
        
        Called by saga executor before each step.
        """
        # Check if this step is targeted
        if self.target_steps and step_name not in self.target_steps:
            return await action(ctx)  # No chaos for this step
        
        # Latency injection
        if self.latency_range:
            delay = self.random.uniform(*self.latency_range) / 1000
            await asyncio.sleep(delay)
            self.injections["latency"] += 1
        
        # Timeout injection
        if self.random.random() < self.timeout_probability:
            self.injections["timeout"] += 1
            await asyncio.sleep(999999)  # Force timeout
        
        # Failure injection
        if self.random.random() < self.failure_rate:
            self.injections["failure"] += 1
            exc_type = self.random.choice(self.exception_types)
            raise exc_type(f"Chaos: Injected failure in {step_name}")
        
        # Normal execution
        return await action(ctx)
    
    def report(self) -> ChaosReport:
        """Generate chaos experiment report."""
        return ChaosReport(
            total_injections=sum(self.injections.values()),
            by_type=dict(self.injections),
            recoveries=dict(self.recoveries),
            effectiveness=self._calculate_effectiveness()
        )
```

## CI/CD Integration

### Pytest Plugin

```python
# conftest.py
import pytest
from sagaz.testing import ChaosMonkey

@pytest.fixture
def chaos(request):
    """Pytest fixture for chaos testing."""
    marker = request.node.get_closest_marker("chaos")
    if marker:
        return ChaosMonkey(**marker.kwargs)
    return None

# Usage in tests
@pytest.mark.chaos(failure_rate=0.2, seed=42)
async def test_with_chaos(chaos):
    saga = MySaga(chaos=chaos)
    await saga.run()
```

### Custom Pytest Commands

```bash
# Run chaos tests with custom parameters
pytest --chaos \
       --failure-rate=0.3 \
       --timeout-prob=0.1 \
       --iterations=500

# Run specific chaos modes
pytest --chaos-mode=latency --latency-range=100,5000
pytest --chaos-mode=timeout --timeout-duration=30
pytest --chaos-mode=resource --memory-leak=5
```

### GitHub Actions Integration

```yaml
# Chaos test matrix
jobs:
  chaos-matrix:
    strategy:
      matrix:
        failure_rate: [0.1, 0.2, 0.3]
        timeout_prob: [0.05, 0.1, 0.15]
    
    steps:
      - name: Chaos test
        run: |
          pytest tests/chaos/ \
            --failure-rate=${{ matrix.failure_rate }} \
            --timeout-prob=${{ matrix.timeout_prob }}
```

## Alternatives Considered

### Alternative 1: Manual Failure Injection

Use test doubles/mocks to inject failures.

**Pros:**
- Fine-grained control
- No new dependencies

**Cons:**
- Tedious and error-prone
- Not systematic
- Engineers skip it

**Decision:** Rejected - not scalable.

### Alternative 2: External Chaos Tools (Gremlin, Chaos Toolkit)

Use existing chaos engineering platforms.

**Pros:**
- Battle-tested
- Rich features

**Cons:**
- Not saga-aware
- Requires infrastructure
- Expensive (Gremlin: $500+/month)

**Decision:** Rejected - need saga-specific chaos.

### Alternative 3: Chaos Only in Production

Only inject faults in production environment.

**Pros:**
- Tests real system

**Cons:**
- Risky
- Slow feedback
- Customer impact

**Decision:** Rejected - test in pre-prod first.

## Consequences

### Positive

1. **Reliable Compensations** - Compensation logic tested systematically
2. **Early Bug Detection** - Find issues in CI, not production
3. **Confidence** - Deploy with proven resilience
4. **Team Training** - Engineers learn to handle failures
5. **Observability** - Discover monitoring gaps

### Negative

1. **Test Duration** - Chaos tests take longer (1000 iterations)
2. **Flakiness** - Random failures can cause false positives
3. **Complexity** - Another testing dimension to manage
4. **Resource Usage** - CI runners need more compute

### Mitigations

| Risk | Mitigation |
|------|------------|
| Long test duration | Run chaos tests in parallel, nightly |
| Test flakiness | Use seeded random for reproducibility |
| False positives | Require N consecutive failures |
| Resource usage | Dedicated CI pool for chaos tests |

## Metrics & Observability

### Chaos Metrics

```python
@dataclass
class ChaosMetrics:
    total_injections: int
    failures_injected: int
    timeouts_injected: int
    latency_injected: int
    
    compensations_triggered: int
    compensations_successful: int
    compensations_failed: int
    
    avg_recovery_time_ms: float
    p95_latency_ms: float
    reliability_percentage: float
```

### Grafana Dashboard

Panels to include:
- Chaos injection rate over time
- Compensation success rate
- Recovery time distribution
- Saga reliability under chaos
- Comparison: with/without chaos

## References

### Production Case Studies

- **Netflix** - Prevented 3 major outages by discovering issues via chaos
- **Stripe** - Reduced payment failures by 40% after systematic chaos testing
- **Amazon** - GameDay program prevents billions in potential losses

## Changelog

| Date | Change |
|------|--------|
| 2025-01-01 | Initial proposal |

---

*Proposed 2025-01-01*
