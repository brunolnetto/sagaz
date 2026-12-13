"""Gradio monitor of persisted saga assets (ADR-039): ``pip install 'sagaz[gradio]'``.

    from sagaz.visualization.gradio import launch
    launch(saga_log="postgresql://...")          # or storage="sqlite:///sagas.db"

``sagaz monitor --ui gradio --saga-log-url URL`` does the same from the command line.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sagaz.visualization.gradio._app import AssetSource, build_app

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def read_token_auth(read_token: str) -> Callable[[str, str], bool]:
    """Gradio ``auth=`` callable: any username, the read token as password."""
    expected = read_token.encode()

    def check(username: str, password: str) -> bool:
        return hmac.compare_digest(password.encode(), expected)

    return check


def launch(
    *,
    saga_log: SagaLogStore | str | None = None,
    storage: SagaStorage | str | None = None,
    host: str = "127.0.0.1",
    port: int = 7860,
    open_browser: bool = False,
    read_token: str | None = None,
    allow_unauthenticated: bool = False,
    **launch_kwargs: Any,
) -> Any:
    """Build the monitor over *saga_log* or *storage* (a store or a URL) and serve it.

    With *read_token*, Gradio's login form guards the app (any username, the
    token as password). Without one it serves only on loopback: a non-loopback
    *host* or ``share=True`` is refused unless *allow_unauthenticated* (insecure).
    """
    exposed = host.lower() not in _LOOPBACK_HOSTS or bool(launch_kwargs.get("share"))
    if read_token is None and exposed and not allow_unauthenticated:
        msg = (
            f"Refusing to serve the unauthenticated asset monitor beyond loopback ({host!r}): "
            "give read_token, or allow_unauthenticated=True to accept open access (insecure)."
        )
        raise ValueError(msg)
    if read_token is not None:
        launch_kwargs.setdefault("auth", read_token_auth(read_token))
        launch_kwargs.setdefault("auth_message", "Sign in with the monitor's read token.")
    app = build_app(AssetSource(saga_log=saga_log, storage=storage))
    return app.launch(server_name=host, server_port=port, inbrowser=open_browser, **launch_kwargs)


__all__ = ["AssetSource", "build_app", "launch", "read_token_auth"]
