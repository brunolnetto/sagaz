"""
Pytest configuration and shared fixtures for saga pattern tests

Optimizations:
- Session-scoped fixtures for expensive setup (Docker containers, K8s manifests)
- Parallel container initialization (all start simultaneously)
- Automatic container availability detection (no env vars needed)
- Reduced sleep times where possible
"""

import warnings

import pytest

# Import parallel container plugin
pytest_plugins = ["tests.conftest_containers"]

# ============================================
# AUTO-USE FIXTURES
# ============================================


@pytest.fixture(autouse=True, scope="session")
def suppress_otel_warnings():
    """
    Suppress OpenTelemetry export warnings during tests.

    The OTel exporter tries to connect to localhost:4317 which doesn't exist
    in test environment, causing harmless but noisy error messages.

    This is session-scoped to keep logging suppressed during session teardown.
    """
    import logging

    # Suppress the OpenTelemetry exporter logger (logs gRPC connection errors)
    otel_loggers = [
        "opentelemetry.exporter.otlp.proto.grpc.exporter",
        "opentelemetry.exporter.otlp.proto.grpc",
        "opentelemetry.sdk.trace.export",
        "grpc._channel",
    ]

    for logger_name in otel_loggers:
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.CRITICAL + 1)  # Disable all logging

    # Also filter out Python warnings as a fallback
    warnings.filterwarnings(
        "ignore",
        message=".*StatusCode.UNAVAILABLE.*",
        category=UserWarning,
    )

    return
    # Don't restore levels - keep suppressed during session teardown


@pytest.fixture(autouse=True)
def fresh_global_saga_config(monkeypatch):
    """Give each test its own global SagaConfig (and its own default in-memory storage).

    A saga id runs once per storage (#535): tests that reuse ids such as "s-1" or
    "ok" must not see each other's runs through the shared default storage.
    """
    from sagaz.core.config import _config

    monkeypatch.setattr(_config, "_global_config", None)


@pytest.fixture(autouse=True)
def quick_compensation_retries(monkeypatch):
    """Compensation retries at the steps' pace, 10 ms doubling, instead of 0.5 s (#970).

    The library's default outlasts a short outage; a test of a failing compensation
    should not wait for one. A test of the default sets it back to 0.5.
    """
    import sagaz.core._backoff as _backoff

    monkeypatch.setattr(_backoff, "COMPENSATION_BASE", 0.01)


@pytest.fixture(autouse=True)
def reset_sse_starlette_shutdown_state():
    """
    Reset sse-starlette's process-global shutdown flag between tests.

    sse-starlette latches ``AppStatus.should_exit`` once any uvicorn server it
    can see (via the SIGTERM handler) begins shutting down, and never resets it.
    Tests that start and stop in-process uvicorn servers would otherwise make
    every later SSE stream in the worker close immediately
    (``httpx.RemoteProtocolError: incomplete chunked read``).
    """
    try:
        from sse_starlette import sse
    except ImportError:
        yield
        return

    def _reset() -> None:
        sse.AppStatus.should_exit = False
        if hasattr(sse, "_thread_state"):
            sse._thread_state.__dict__.pop("shutdown_state", None)

    _reset()
    yield
    _reset()


# ============================================
# KUBERNETES MANIFEST FIXTURES (CACHED)
# ============================================


@pytest.fixture(scope="session")
def k8s_manifests():
    """
    Load and cache all K8s manifests at session start.
    Prevents repeated file I/O.
    """
    import yaml

    manifests = {}
    manifest_files = [
        "k8s/configmap.yaml",
        "k8s/outbox-worker.yaml",
        "k8s/postgresql.yaml",
        "k8s/migration-job.yaml",
        "k8s/prometheus-monitoring.yaml",
    ]

    for filepath in manifest_files:
        try:
            with open(filepath) as f:
                manifests[filepath] = list(yaml.safe_load_all(f))
        except FileNotFoundError:
            manifests[filepath] = None

    return manifests


# ============================================
# SESSION-SCOPED CONTAINER FIXTURES
# Containers start LAZILY when first requested by a test.
# Use ``--no-containers`` or ``SAGAZ_NO_CONTAINERS=1`` to skip all.
# ============================================


class _ExternalPostgres:
    """Stands in for a PostgreSQL container when ``SAGAZ_TEST_POSTGRES_URL`` is set."""

    def __init__(self, url: str) -> None:
        self._url = url.replace("postgresql://", "postgresql+psycopg2://", 1)

    def get_connection_url(self) -> str:
        return self._url


@pytest.fixture(scope="session")
def postgres_container(request):
    """PostgreSQL container (started lazily on first use).

    Set ``SAGAZ_TEST_POSTGRES_URL`` to a superuser URL of an existing server to
    run the PostgreSQL tests without Docker (tests create their own databases).
    """
    import os

    if url := os.environ.get("SAGAZ_TEST_POSTGRES_URL"):
        return _ExternalPostgres(url)
    container_manager = request.getfixturevalue("container_manager")
    if not container_manager:
        pytest.skip("testcontainers not available")
    container_manager.ensure_postgres()
    if not container_manager.available.get("postgres"):
        pytest.skip(f"PostgreSQL: {container_manager.errors.get('postgres', 'unavailable')}")
    return container_manager.containers["postgres"]


class _ExternalRedis:
    """Stands in for a Redis container when ``SAGAZ_TEST_REDIS_URL`` is set."""

    def __init__(self, url: str) -> None:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        self._host = parts.hostname or "localhost"
        self._port = parts.port or 6379

    def get_container_host_ip(self) -> str:
        return self._host

    def get_exposed_port(self, port: int) -> int:
        return self._port


@pytest.fixture(scope="session")
def redis_container(request):
    """Redis container (started lazily on first use).

    Set ``SAGAZ_TEST_REDIS_URL`` to the URL of an existing server to run the Redis
    tests without Docker.
    """
    import os

    if url := os.environ.get("SAGAZ_TEST_REDIS_URL"):
        return _ExternalRedis(url)
    container_manager = request.getfixturevalue("container_manager")
    if not container_manager:
        pytest.skip("testcontainers not available")
    container_manager.ensure_redis()
    if not container_manager.available.get("redis"):
        pytest.skip(f"Redis: {container_manager.errors.get('redis', 'unavailable')}")
    return container_manager.containers["redis"]


@pytest.fixture(scope="session")
def kafka_container(container_manager):
    """Kafka container (started lazily on first use)."""
    if not container_manager:
        pytest.skip("testcontainers not available")
    container_manager.ensure_kafka()
    if not container_manager.available.get("kafka"):
        pytest.skip(f"Kafka: {container_manager.errors.get('kafka', 'unavailable')}")
    return container_manager.containers["kafka"]


@pytest.fixture(scope="session")
def rabbitmq_container(container_manager):
    """RabbitMQ container (started lazily on first use)."""
    if not container_manager:
        pytest.skip("testcontainers not available")
    container_manager.ensure_rabbitmq()
    if not container_manager.available.get("rabbitmq"):
        pytest.skip(f"RabbitMQ: {container_manager.errors.get('rabbitmq', 'unavailable')}")
    return container_manager.containers["rabbitmq"]


@pytest.fixture(scope="session")
def localstack_container(container_manager):
    """LocalStack container with S3 and KMS (started lazily on first use)."""
    if not container_manager:
        pytest.skip("testcontainers not available")
    container_manager.ensure_localstack()
    if not container_manager.available.get("localstack"):
        pytest.skip(f"LocalStack: {container_manager.errors.get('localstack', 'unavailable')}")
    return container_manager.containers["localstack"]


@pytest.fixture(scope="session")
def postgres_connection_string(postgres_container):
    """Get PostgreSQL connection string from container."""
    if postgres_container is None:
        return None
    return postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )


@pytest.fixture(scope="session")
def redis_url(redis_container):
    """Get Redis URL from container."""
    if redis_container is None:
        return None
    host = redis_container.get_container_host_ip()
    port = redis_container.get_exposed_port(6379)
    return f"redis://{host}:{port}"


# ============================================
# SESSION-SCOPED STORAGE FIXTURES
# These avoid repeated schema initialization
# ============================================

# Check for storage backends
try:
    import asyncpg

    ASYNCPG_AVAILABLE = True
except ImportError:
    ASYNCPG_AVAILABLE = False

try:
    import redis.asyncio

    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False


@pytest.fixture(scope="session")
def postgres_storage_factory(postgres_connection_string):
    """
    Factory to create PostgreSQL storage instances using the session container.

    Usage:
        def test_something(postgres_storage_factory):
            async with postgres_storage_factory() as storage:
                await storage.save_saga_state(...)
    """
    if not ASYNCPG_AVAILABLE or postgres_connection_string is None:
        return None

    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    def factory():
        return PostgreSQLSagaStorage(postgres_connection_string)

    return factory


@pytest.fixture(scope="session")
def redis_storage_factory(redis_url):
    """
    Factory to create Redis storage instances using the session container.

    Usage:
        def test_something(redis_storage_factory):
            async with redis_storage_factory() as storage:
                await storage.save_saga_state(...)
    """
    if not REDIS_AVAILABLE or redis_url is None:
        return None

    from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

    def factory(**kwargs):
        return RedisSagaStorage(redis_url=redis_url, **kwargs)

    return factory


@pytest.fixture
async def isolated_postgres_url(postgres_container):
    """Create a dedicated PostgreSQL database for one test."""
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4

    asyncpg = pytest.importorskip("asyncpg")

    admin_url = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://",
        "postgresql://",
    )
    database_name = f"sagaz_test_{uuid4().hex}"

    admin = await asyncpg.connect(admin_url)
    try:
        await admin.execute(f'CREATE DATABASE "{database_name}"')
    finally:
        await admin.close()

    parts = urlsplit(admin_url)
    database_url = urlunsplit(parts._replace(path=f"/{database_name}"))

    try:
        yield database_url
    finally:
        admin = await asyncpg.connect(admin_url)
        try:
            await admin.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1
                  AND pid <> pg_backend_pid()
                """,
                database_name,
            )
            await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
        finally:
            await admin.close()


@pytest.fixture
async def app_role_url(isolated_postgres_url):
    """DSN of a fresh NOSUPERUSER NOBYPASSRLS role that may create tables in the test database.

    Tables it creates are owned by it, so FORCE row-level security applies to it (ADR-020).
    """
    from urllib.parse import urlsplit, urlunsplit
    from uuid import uuid4

    asyncpg = pytest.importorskip("asyncpg")

    role = f"sagaz_app_{uuid4().hex[:8]}"
    password = uuid4().hex
    admin = await asyncpg.connect(isolated_postgres_url)
    try:
        await admin.execute(
            f"CREATE ROLE {role} LOGIN PASSWORD '{password}' NOSUPERUSER NOBYPASSRLS"
        )
        await admin.execute(f"GRANT ALL ON SCHEMA public TO {role}")
    finally:
        await admin.close()

    parts = urlsplit(isolated_postgres_url)
    netloc = f"{role}:{password}@{parts.hostname}:{parts.port}"
    try:
        yield urlunsplit(parts._replace(netloc=netloc))
    finally:
        admin = await asyncpg.connect(isolated_postgres_url)
        try:
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", role
            )
            await admin.execute(f"DROP OWNED BY {role}")
            await admin.execute(f"DROP ROLE {role}")
        finally:
            await admin.close()


@pytest.fixture(scope="module")
def logical_postgres_dsn():
    """Superuser DSN of a PostgreSQL with ``wal_level=logical`` (CDC tests, ADR-011).

    ``SAGAZ_CDC_PG_DSN`` points at an existing server instead of starting a container.
    """
    import os

    dsn = os.environ.get("SAGAZ_CDC_PG_DSN")
    if dsn:
        yield dsn
        return
    if os.environ.get("SAGAZ_NO_CONTAINERS"):
        pytest.skip("containers disabled")
    try:
        from testcontainers.postgres import PostgresContainer
    except ImportError:
        pytest.skip("testcontainers not available")
    container = PostgresContainer("postgres:16-alpine").with_command(
        "postgres -c wal_level=logical -c max_replication_slots=4 -c max_wal_senders=4"
    )
    try:
        container.start()
    except Exception as exc:  # Docker unavailable
        pytest.skip(f"PostgreSQL container unavailable: {exc}")
    try:
        yield container.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")
    finally:
        container.stop()
