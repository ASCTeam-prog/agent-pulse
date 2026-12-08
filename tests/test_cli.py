"""CLI source-selection tests (no terminal is opened)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_pulse import cli
from agent_pulse.models import Capabilities, Session
from agent_pulse.sources import DemoSource


class FakeSource:
    name = "opencode"
    snapshot_root = None

    def __init__(self, sessions: list[Session]) -> None:
        self._sessions = sessions

    def sessions(self, limit: int = 100) -> list[Session]:
        return self._sessions[:limit]

    def turns(self, session: Session) -> list[Any]:
        return []

    def capabilities(self, session: Session) -> Capabilities:
        return session.capabilities


class FakeApp:
    instances: list[FakeApp] = []

    def __init__(self, source: object, **kwargs: Any) -> None:
        self.source = source
        self.kwargs = kwargs
        FakeApp.instances.append(self)

    def run(self) -> None:
        pass


@pytest.fixture
def fake_app(monkeypatch: pytest.MonkeyPatch) -> type[FakeApp]:
    FakeApp.instances = []
    monkeypatch.setattr(cli, "PulseApp", FakeApp)
    return FakeApp


def _run(
    *,
    demo: bool = False,
    source: cli.SourceChoice = cli.SourceChoice.AUTO,
    db: Path | None = None,
) -> FakeApp:
    cli._run(
        demo=demo,
        source=source,
        db=db,
        speed=1.0,
        refresh=2.0,
        version=False,
    )
    assert FakeApp.instances
    return FakeApp.instances[-1]


def test_explicit_opencode_without_a_database_stays_empty(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "discover_opencode", lambda: None)

    app = _run(source=cli.SourceChoice.OPENCODE)

    assert app.source is None
    assert app.kwargs["demo"] is False
    assert app.kwargs["empty_title"] == "No local OpenCode database"
    assert "No OpenCode database was found" in app.kwargs["empty_detail"]


def test_explicit_opencode_with_an_empty_database_stays_empty(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeSource([])
    monkeypatch.setattr(cli, "discover_opencode", lambda: source)

    app = _run(source=cli.SourceChoice.OPENCODE)

    assert app.source is source
    assert app.kwargs["demo"] is False


def test_auto_with_no_sessions_falls_back_to_the_demo(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "discover_opencode", lambda: FakeSource([]))

    app = _run()

    assert isinstance(app.source, DemoSource)
    assert app.kwargs["demo"] is True
    assert "No local OpenCode sessions" in app.kwargs["notice"]


def test_auto_with_no_installation_falls_back_to_the_demo(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "discover_opencode", lambda: None)

    app = _run()

    assert isinstance(app.source, DemoSource)
    assert "No local OpenCode installation" in app.kwargs["notice"]


def test_auto_uses_live_sessions_when_present(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeSource([object()])  # a non-empty session list is all the check needs

    monkeypatch.setattr(cli, "discover_opencode", lambda: source)

    app = _run()

    assert app.source is source
    assert app.kwargs["demo"] is False
    assert app.kwargs["notice"] is None


def test_demo_flag_overrides_the_source(
    fake_app: type[FakeApp], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "discover_opencode", lambda: FakeSource([object()]))

    app = _run(demo=True, source=cli.SourceChoice.OPENCODE)

    assert isinstance(app.source, DemoSource)
    assert app.kwargs["demo"] is True
