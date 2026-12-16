"""Counts the storage calls that fail: ``sagaz_storage_errors_total`` (#735).

Every storage interface (saga, outbox, snapshot, event store, saga log, and the
choreography participant state) derives from :class:`InstrumentedStorage`. When a
backend class is defined, it wraps each public ``async`` method the class has, its
own and inherited, so a method added later is counted without more code. The wrapper
counts one error per call that raises to its caller, with these labels:

- ``store``: the interface (``_storage_metrics_store``);
- ``backend``: ``_storage_metrics_backend`` if the class sets it, else read from its
  module name (``...backends.postgresql.saga`` is ``postgresql``). A class whose
  backend cannot be told, such as a wrapper that delegates to another store, is not
  wrapped: the store it delegates to counts the failure;
- ``operation``: the method name;
- ``kind``: what failed, from the exception's class (:func:`error_kind`).

Only the outermost storage call counts: a method that calls another public method
of a store, and lets its error through, is one failed call, not two. Retries inside
a backend happen below that call, so a call counts once, after its retries.

A miss is not an error: :class:`~sagaz.core.storage.core.errors.NotFoundError`,
``SagaNotFoundError``, ``KeyError`` and ``FileNotFoundError`` (what the backends
raise for a record that does not exist). Neither is ``NotImplementedError``, which
says that a backend does not offer an operation, and which callers catch to fall back.
"""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar, Concatenate, ParamSpec, TypeVar

if TYPE_CHECKING:
    import prometheus_client

P = ParamSpec("P")
R = TypeVar("R")
S = TypeVar("S")

#: The ``backend`` label values (docs/reference/metrics.md, "Signals contract").
BACKENDS = ("postgresql", "sqlite", "redis", "memory", "s3", "filesystem")
#: The ``kind`` label values.
KINDS = ("connection", "timeout", "serialization", "transaction", "concurrency", "capacity")
OTHER = "other"

STORAGE_ERRORS: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    STORAGE_ERRORS = Counter(
        "sagaz_storage_errors_total",
        "Storage calls that raised to their caller, after the backend's own retries",
        ["store", "backend", "operation", "kind"],
    )
except ImportError:  # pragma: no cover - prometheus-client is optional
    STORAGE_ERRORS = None

#: Set while a storage call runs, so that the calls it makes are not counted again.
_IN_CALL: ContextVar[bool] = ContextVar("sagaz_storage_call", default=False)
_MARK = "__sagaz_storage_operation__"

#: Exception class names (from asyncpg, redis, aiosqlite, botocore and the standard
#: library) and the kind each one is. The classes of sagaz are matched first, by
#: ``isinstance`` (:func:`_sagaz_kinds`), so a third-party class that shares a sagaz
#: name (asyncpg's ``SerializationError`` is a transaction conflict) is matched here.
_KIND_BY_NAME = {
    "TimeoutError": "timeout",
    "QueryCanceledError": "timeout",
    "ConnectTimeoutError": "timeout",
    "ReadTimeoutError": "timeout",
    "ConnectionError": "connection",
    "ConnectionDoesNotExistError": "connection",
    "PostgresConnectionError": "connection",
    "CannotConnectNowError": "connection",
    "InterfaceError": "connection",
    "EndpointConnectionError": "connection",
    "BusyLoadingError": "connection",
    "JSONDecodeError": "serialization",
    "UnicodeError": "serialization",
    "PicklingError": "serialization",
    "UnpicklingError": "serialization",
    "DataError": "serialization",
    "TransactionRollbackError": "transaction",
    "InFailedSQLTransactionError": "transaction",
    "WatchError": "concurrency",
    "LockNotAvailableError": "concurrency",
    "InsufficientResourcesError": "capacity",
    "TooManyConnectionsError": "capacity",
    "OutOfMemoryError": "capacity",
    "MemoryError": "capacity",
}


def _sagaz_kinds() -> tuple[tuple[type[BaseException], str], ...]:
    """The storage errors of sagaz and their kinds (imported late: they import storage)."""
    from sagaz.core.storage._saga_errors import SagaStorageConnectionError
    from sagaz.core.storage.core import errors

    return (
        (errors.ConnectionError, "connection"),
        (SagaStorageConnectionError, "connection"),
        (errors.SerializationError, "serialization"),
        (errors.TransactionError, "transaction"),
        (errors.ConcurrencyError, "concurrency"),
        (errors.CapacityError, "capacity"),
    )


def _not_errors() -> tuple[type[BaseException], ...]:
    """Exceptions that do not count: misses, and operations a backend does not offer."""
    from sagaz.core.storage._saga_errors import SagaNotFoundError
    from sagaz.core.storage.core.errors import NotFoundError

    return (NotFoundError, SagaNotFoundError, KeyError, FileNotFoundError, NotImplementedError)


def error_kind(exc: BaseException) -> str | None:
    """The ``kind`` label of *exc*, or ``None`` when it is not a storage error."""
    if isinstance(exc, _not_errors()):
        return None
    for cls, kind in _sagaz_kinds():
        if isinstance(exc, cls):
            return kind
    for cls in type(exc).__mro__:
        if cls.__name__ in _KIND_BY_NAME:
            return _KIND_BY_NAME[cls.__name__]
    return OTHER


def backend_of(cls: type) -> str | None:
    """The ``backend`` label of a storage class, or ``None`` when it cannot be told."""
    declared = getattr(cls, "_storage_metrics_backend", None)
    if declared in BACKENDS:
        return str(declared)
    for token in reversed(re.split(r"[._]", cls.__module__)):
        if token in BACKENDS:
            return token
    return None


def record_error(store: str, backend: str, operation: str, exc: BaseException) -> None:
    """Count one failed storage call, unless *exc* is not a storage error."""
    kind = error_kind(exc)
    if kind is None or STORAGE_ERRORS is None:
        return
    STORAGE_ERRORS.labels(store=store, backend=backend, operation=operation, kind=kind).inc()


def counted(
    func: Callable[Concatenate[S, P], Awaitable[R]],
    store: str,
    backend: str,
) -> Callable[Concatenate[S, P], Coroutine[object, object, R]]:
    """*func*, counting a failed call as ``sagaz_storage_errors_total``."""
    operation = func.__name__

    @functools.wraps(func)
    async def call(self: S, /, *args: P.args, **kwargs: P.kwargs) -> R:
        if _IN_CALL.get():
            return await func(self, *args, **kwargs)
        token = _IN_CALL.set(True)
        try:
            return await func(self, *args, **kwargs)
        except Exception as exc:
            record_error(store, backend, operation, exc)
            raise
        finally:
            _IN_CALL.reset(token)

    setattr(call, _MARK, True)
    return call


def _operations(cls: type) -> dict[str, Callable[..., Coroutine[object, object, object]]]:
    """The public ``async`` methods of *cls* not wrapped yet, abstract ones aside."""
    found = {}
    for name in dir(cls):
        if name.startswith("_"):
            continue
        member = inspect.getattr_static(cls, name)
        if not inspect.iscoroutinefunction(member) or getattr(member, _MARK, False):
            continue
        if not getattr(member, "__isabstractmethod__", False):
            found[name] = member
    return found


class InstrumentedStorage:
    """Base of the storage interfaces: counts the failed calls of every backend."""

    #: The ``store`` label: each interface sets it (``class SagaStorage(..., store="saga")``).
    _storage_metrics_store: ClassVar[str] = ""
    #: The ``backend`` label; read from the module name when not set.
    _storage_metrics_backend: ClassVar[str | None] = None

    def __init_subclass__(cls, store: str | None = None, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if store is not None:
            cls._storage_metrics_store = store
        backend = backend_of(cls)
        if not cls._storage_metrics_store or backend is None:
            return
        for name, method in _operations(cls).items():
            setattr(cls, name, counted(method, cls._storage_metrics_store, backend))
