"""Synthetic Safe Rollback tests.

These tests build a throwaway git repository that mimics OpenCode's shadow
snapshot store.  The user worktree is a separate directory, so nothing outside
``tmp_path`` is ever touched.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_pulse.models import (
    FileChange,
    FileStatus,
    Session,
    SnapshotRef,
    Turn,
)
from agent_pulse.rollback import RollbackService, default_backup_root

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="git is required for Safe Rollback tests")

BEFORE = {
    "alpha.txt": "alpha v1\n",
    "beta.txt": "beta v1\n",
    "remove.txt": "remove me\n",
}
AFTER = {
    "alpha.txt": "alpha v2\n",
    "beta.txt": "beta v1\n",
    "new.txt": "new file\n",
}


def _git(repo: Path, *args: str) -> str:
    assert GIT is not None
    result = subprocess.run(
        [GIT, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _write_text(path: Path, content: str) -> None:
    # Keep LF in the worktree so the drift check sees the same bytes as the
    # git blob, regardless of the host's autocrlf configuration.
    path.write_text(content, encoding="utf-8", newline="\n")


def _write_state(root: Path, state: dict[str, str]) -> None:
    for name, content in state.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_text(path, content)


def _make_turn(tmp_path: Path) -> tuple[Session, Turn, Path, Path]:
    """Create a before/after tree pair plus a matching user worktree."""
    snapshot_source = tmp_path / "snapshot-source"
    snapshot_source.mkdir()
    _git(snapshot_source, "init", "--quiet")
    _write_state(snapshot_source, BEFORE)
    _git(snapshot_source, "add", "-A")
    before_tree = _git(snapshot_source, "write-tree")

    _write_text(snapshot_source / "alpha.txt", AFTER["alpha.txt"])
    _write_text(snapshot_source / "new.txt", AFTER["new.txt"])
    (snapshot_source / "remove.txt").unlink()
    _git(snapshot_source, "add", "-A")
    after_tree = _git(snapshot_source, "write-tree")

    project = tmp_path / "project"
    project.mkdir()
    _write_state(project, AFTER)

    repo = snapshot_source / ".git"
    now = datetime.now(UTC)
    session = Session(
        id="synthetic-session",
        source="opencode",
        title="Synthetic rollback fixture",
        directory=project,
        created_at=now,
        updated_at=now,
        project_id="synthetic-project",
    )
    turn = Turn(
        id="synthetic-turn",
        session_id=session.id,
        index=1,
        timestamp=now,
        snapshot_before=SnapshotRef(tree=before_tree, repo=repo, worktree=project),
        snapshot_after=SnapshotRef(tree=after_tree, repo=repo, worktree=project),
    )
    return session, turn, project, repo


def _service(repo: Path, tmp_path: Path) -> RollbackService:
    return RollbackService(repo, backup_root=tmp_path / "backups")


def test_backup_root_can_be_overridden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_PULSE_DATA_DIR", str(tmp_path))
    assert default_backup_root() == tmp_path / "backups"


def test_resolved_pairs_stay_scoped_to_their_worktree(tmp_path: Path) -> None:
    session, turn, _project, repo = _make_turn(tmp_path)
    other_project = tmp_path / "other-project"
    other_project.mkdir()
    _write_state(other_project, AFTER)
    now = datetime.now(UTC)
    other_session = Session(
        id="other-session",
        source="opencode",
        title="Same trees, different worktree",
        directory=other_project,
        created_at=now,
        updated_at=now,
    )
    before = turn.snapshot_before
    after = turn.snapshot_after
    assert before is not None and after is not None
    other_turn = Turn(
        id="other-turn",
        session_id=other_session.id,
        index=1,
        timestamp=now,
        snapshot_before=SnapshotRef(tree=before.tree, repo=repo, worktree=other_project),
        snapshot_after=SnapshotRef(tree=after.tree, repo=repo, worktree=other_project),
    )
    service = _service(repo, tmp_path)

    first = service.resolve(session, turn)
    second = service.resolve(other_session, other_turn)

    assert first is not None and first.worktree == session.directory
    assert second is not None and second.worktree == other_project


def test_changes_for_turn_reads_the_snapshot_pair(tmp_path: Path) -> None:
    session, turn, _project, repo = _make_turn(tmp_path)
    service = _service(repo, tmp_path)

    changes = service.changes_for_turn(session, turn)
    by_path = {change.path: change for change in changes}

    assert set(by_path) == {"alpha.txt", "new.txt", "remove.txt"}
    assert by_path["alpha.txt"].status is FileStatus.MODIFIED
    assert by_path["new.txt"].status is FileStatus.ADDED
    assert by_path["remove.txt"].status is FileStatus.DELETED
    assert by_path["alpha.txt"].additions == 1
    assert by_path["alpha.txt"].deletions == 1
    assert "alpha v1" in service.diff_text(session, turn)


def test_rollback_restores_and_deletes_with_a_backup(tmp_path: Path) -> None:
    session, turn, project, repo = _make_turn(tmp_path)
    service = _service(repo, tmp_path)
    paths = [change.path for change in service.changes_for_turn(session, turn)]

    result = service.apply(session, turn, paths)

    assert result.applied
    assert result.skipped == []
    assert (project / "alpha.txt").read_text(encoding="utf-8") == BEFORE["alpha.txt"]
    assert (project / "beta.txt").read_text(encoding="utf-8") == BEFORE["beta.txt"]
    assert (project / "remove.txt").read_text(encoding="utf-8") == BEFORE["remove.txt"]
    assert not (project / "new.txt").exists()

    assert result.backup_dir is not None
    manifest = json.loads((result.backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["session_id"] == session.id
    assert manifest["turn_id"] == turn.id
    entries = {entry["path"]: entry for entry in manifest["files"]}
    assert set(entries) == {"alpha.txt", "new.txt", "remove.txt"}
    assert entries["alpha.txt"]["backup"] is not None
    backup = Path(entries["alpha.txt"]["backup"])
    assert backup.read_text(encoding="utf-8") == AFTER["alpha.txt"]
    assert entries["new.txt"]["action"] == "delete"
    assert Path(entries["new.txt"]["backup"]).read_text(encoding="utf-8") == AFTER["new.txt"]
    assert entries["remove.txt"]["backup"] is None


def test_backup_directory_stays_inside_the_backup_root(tmp_path: Path) -> None:
    session, turn, _project, repo = _make_turn(tmp_path)
    session = replace(session, id="../../escaped")
    service = _service(repo, tmp_path)
    paths = [change.path for change in service.changes_for_turn(session, turn)]

    result = service.apply(session, turn, paths)

    assert result.applied
    assert result.backup_dir is not None
    assert result.backup_dir.parent.parent == tmp_path / "backups"
    assert result.backup_dir.name == "escaped"
    assert (result.backup_dir / "manifest.json").is_file()


def test_rollback_blocks_a_drifted_file_and_respects_selection(tmp_path: Path) -> None:
    session, turn, project, repo = _make_turn(tmp_path)
    service = _service(repo, tmp_path)
    changes = service.changes_for_turn(session, turn)
    paths = [change.path for change in changes]

    alpha = project / "alpha.txt"
    _write_text(alpha, "local edit after the turn\n")

    blocked = service.apply(session, turn, paths)
    assert blocked.applied == []
    assert blocked.backup_dir is None
    assert [item.change.path for item in blocked.skipped] == ["alpha.txt"]
    assert "changed after this turn" in (blocked.skipped[0].reason or "")
    assert alpha.read_text(encoding="utf-8") == "local edit after the turn\n"
    assert (project / "new.txt").exists()

    selected = [path for path in paths if path != "alpha.txt"]
    applied = service.apply(session, turn, selected)
    assert {change.path for change in applied.applied} == {"new.txt", "remove.txt"}
    assert alpha.read_text(encoding="utf-8") == "local edit after the turn\n"
    assert (project / "remove.txt").exists()
    assert not (project / "new.txt").exists()


def test_rollback_refuses_paths_outside_the_worktree(tmp_path: Path) -> None:
    session, turn, project, repo = _make_turn(tmp_path)
    service = _service(repo, tmp_path)
    outside = project.parent / "outside.txt"
    _write_text(outside, "do not touch\n")
    turn.file_changes.append(
        FileChange(path="../outside.txt", status=FileStatus.MODIFIED)
    )

    changes = service.changes_for_turn(session, turn)
    assert any(change.path == "../outside.txt" for change in changes)
    plan = service.plan(session, turn, ["../outside.txt"])
    assert plan == []

    result = service.apply(session, turn, ["../outside.txt"])
    assert result.applied == []
    assert result.messages == ["No files selected for rollback."]
    assert outside.read_text(encoding="utf-8") == "do not touch\n"
