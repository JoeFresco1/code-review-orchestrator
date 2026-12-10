"""Offline-by-default test session configuration."""

from __future__ import annotations

import socket

import pytest


@pytest.fixture(autouse=True)
def offline_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail fast when a test outside the opt-in live suite opens a connection."""
    if request.node.get_closest_marker("live") is not None:
        return

    def deny_connection(*args: object, **kwargs: object) -> None:
        raise RuntimeError("network access is disabled in the default suite; use @pytest.mark.live")

    monkeypatch.delenv("CODE_REVIEW_MODEL_API_KEY", raising=False)
    monkeypatch.setattr(socket.socket, "connect", deny_connection)
    monkeypatch.setattr(socket, "create_connection", deny_connection)
