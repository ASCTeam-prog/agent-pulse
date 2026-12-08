"""Tests for the demo and real OpenCode sources.

The real-database tests are strictly read-only: connections are opened with
SQLite ``mode=ro`` and every assertion works on structure only, so session
titles or message content are never printed.  They skip cleanly on machines
without a local OpenCode installation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_pulse.models import (
    FileStatus,
    Session,
    SessionStatus,
    StepKind,
    StepStatus,
)
from agent_pulse.rollback import RollbackService
from agent_pulse.sources import (
    DemoSource,
    OpenCodeSQLiteSource,
    discover_opencode,
)

# ---------------------------------------------------------------------------
# Demo source
# ---------------------------------------------------------------------------


def test_demo_source_has_two_sessions_and_a_complete_timeline() -> None:
    source = DemoSource(speed=1.0, start_offset=10_000)

    sessions = source.sessions()

    assert len(sessions) == 2
    assert [session.id for session in sessions] == ["demo-live-auth", "demo-idle-cli"]
    assert all(session.source == "demo" for session in sessions)
    assert all(session.status is SessionStatus.IDLE for session in sessions)

    live = sessions[0]
    assert live.capabilities.snapshots is False
    assert live.capabilities.rollback is False
    assert live.usage.total_tokens > 0
    assert live.usage.cost > 0
    assert live.usage.total_tokens == sum(
        turn.usage.total_tokens for turn in source.turns(live)
    )

    turns = source.turns(live)
    assert [turn.index for turn in turns] == [1, 2, 3, 4]
    assert len({turn.id for turn in turns}) == len(turns)
    assert [turn.id for turn in turns][-1] == "demo-live-turn-4"

    for turn in turns:
        assert turn.steps
        for step in turn.steps:
            assert step.session_id == live.id
            assert step.turn_id == turn.id
            assert step.timestamp is not None
    assert all(turn.model for turn in turns[1:])

    steps = [step for turn in turns for step in turn.steps]
    assert any(step.kind is StepKind.USER for step in steps)
    assert any(step.kind is StepKind.THINKING for step in steps)
    assert any(step.kind is StepKind.TOOL for step in steps)
    assert any(step.kind is StepKind.TEXT for step in steps)
    assert any(step.status is StepStatus.ERROR for step in steps)

    changes = [change for turn in turns for change in turn.file_changes]
    assert {change.path for change in changes} == {
        "src/auth/session.py",
        "tests/test_auth.py",
    }
    assert all(not Path(change.path).is_absolute() for change in changes)
    assert all(change.diff for change in changes)

    idle = sessions[1]
    idle_turns = source.turns(idle)
    assert len(idle_turns) == 1
    assert idle_turns[0].steps[0].kind is StepKind.USER


def test_demo_source_reports_streaming_progress() -> None:
    # At ~3.7s the first live turn is done and the second turn is mid tool call.
    source = DemoSource(speed=0.05, start_offset=3.7)

    live = source.sessions()[0]
    assert live.status is SessionStatus.LIVE

    turns = source.turns(live)
    assert len(turns) == 2
    assert turns[0].status is StepStatus.OK
    assert turns[1].status is StepStatus.RUNNING

    running = [step for step in turns[1].steps if step.status is StepStatus.RUNNING]
    assert running
    assert any(step.output for step in running)
    assert 0 < turns[1].usage.total_tokens < 12_480 + 1_240 + 820 + 18_400


def test_demo_source_empty_database_contract() -> None:
    source = DemoSource()
    sessions = source.sessions(limit=1)
    assert len(sessions) == 1
    assert source.capabilities(sessions[0]).rollback is False


# ---------------------------------------------------------------------------
# Real OpenCode database (read-only)
# ---------------------------------------------------------------------------


def _real_source() -> OpenCodeSQLiteSource:
    source = discover_opencode()
    if source is None or not source.db_path.is_file():
        pytest.skip("OpenCode database is not installed on this machine")
    return source


def test_opencode_opens_database_read_only() -> None:
    source = _real_source()

    with source._connect() as connection:  # noqa: SLF001 - verify the safety contract
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "session" in tables or "session_v2" in tables


def test_opencode_sessions_and_turns_are_well_formed() -> None:
    source = _real_source()

    sessions = source.sessions()
    assert sessions
    assert len({session.id for session in sessions}) == len(sessions)
    assert all(session.source == "opencode" for session in sessions)
    assert all(session.title.strip() for session in sessions)
    assert all(session.updated_at.tzinfo is not None for session in sessions)
    assert sum(session.turn_count for session in sessions) > 0

    total_turns = 0
    for session in sessions:
        turns = source.turns(session)
        total_turns += len(turns)
        assert [turn.index for turn in turns] == list(range(1, len(turns) + 1))
        for turn in turns:
            assert turn.session_id == session.id
            assert turn.steps, f"turn {turn.index} in a local session has no steps"
            for step in turn.steps:
                assert step.session_id == session.id
                assert step.turn_id == turn.id
                assert step.timestamp.tzinfo is not None
    assert total_turns > 0


def test_opencode_uses_snapshots_as_safe_relative_changes() -> None:
    source = _real_source()
    if not source.snapshot_root or not source.snapshot_root.is_dir():
        pytest.skip("OpenCode snapshot store is not available")
    service = RollbackService(source.snapshot_root)
    if not service.available:
        pytest.skip("git is not available for snapshot inspection")

    resolved = False
    for session in source.sessions():
        for turn in source.turns(session):
            if not turn.has_snapshot:
                continue
            if service.resolve(session, turn) is None:
                continue
            changes = service.changes_for_turn(session, turn)
            for change in changes:
                assert change.path
                assert not Path(change.path).is_absolute()
                assert ".." not in Path(change.path).parts
                assert change.status in set(FileStatus)
            diff = service.diff_text(session, turn)
            assert isinstance(diff, str)
            resolved = True
            break
        if resolved:
            break

    if not resolved:
        pytest.skip("no snapshot pair from the local database could be resolved")


def test_opencode_missing_database_is_an_empty_source(tmp_path: Path) -> None:
    source = OpenCodeSQLiteSource(tmp_path / "does-not-exist.db")
    assert source.sessions() == []
    empty = Session(
        id="none",
        source="opencode",
        title="none",
        directory=None,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    assert source.turns(empty) == []
