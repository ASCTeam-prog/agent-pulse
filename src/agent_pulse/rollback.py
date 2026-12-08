"""Safe file-level rollback for OpenCode shadow-git snapshots.

OpenCode stores snapshots as git *tree* objects in a separate "shadow" git
repository.  We never run ``git checkout`` against the user's repository:
old file contents are read from the tree, the current file is backed up, and
only then is the file replaced atomically.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .models import (
    FileChange,
    FileStatus,
    Session,
    Turn,
)

_TREE_RE = re.compile(r"^[0-9a-f]{40,64}$")
_MAX_DIFF_BYTES = 2_000_000


@dataclass(frozen=True, slots=True)
class SnapshotPair:
    repo: Path
    before: str
    after: str
    worktree: Path


@dataclass(slots=True)
class RollbackFile:
    change: FileChange
    action: str = "skip"  # restore | delete | skip
    safe: bool = False
    reason: str | None = None
    old_content: bytes | None = None


@dataclass(slots=True)
class RollbackResult:
    applied: list[FileChange] = field(default_factory=list)
    skipped: list[RollbackFile] = field(default_factory=list)
    backup_dir: Path | None = None
    messages: list[str] = field(default_factory=list)


def default_backup_root() -> Path:
    override = os.environ.get("AGENT_PULSE_DATA_DIR")
    if override:
        return Path(override).expanduser() / "backups"
    home = Path.home()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else home / "AppData" / "Local"
        return root / "agent-pulse" / "backups"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "agent-pulse" / "backups"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser() / "agent-pulse" / "backups"
    return home / ".local" / "share" / "agent-pulse" / "backups"


class RollbackService:
    def __init__(
        self,
        snapshot_root: Path | None,
        *,
        git_executable: str | None = None,
        backup_root: Path | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.snapshot_root = snapshot_root
        self.git = git_executable or shutil.which("git")
        self.backup_root = backup_root or default_backup_root()
        self.timeout = timeout
        self._repos: list[Path] | None = None
        self._resolved: dict[tuple[str, str, str], SnapshotPair | None] = {}
        self._changes: dict[tuple[str, str], list[FileChange]] = {}

    @property
    def available(self) -> bool:
        return bool(self.git and self.snapshot_root and self.snapshot_root.is_dir())

    # ------------------------------------------------------------------ git
    def _run(self, repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if not self.git:
            raise RuntimeError("git executable was not found")
        env = os.environ.copy()
        env["GIT_OPTIONAL_LOCKS"] = "0"
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_PAGER"] = "cat"
        return subprocess.run(
            [self.git, "--no-pager", "--git-dir", str(repo), *args],
            capture_output=True,
            timeout=self.timeout,
            env=env,
            check=False,
        )

    def _repo_dirs(self) -> list[Path]:
        if self._repos is not None:
            return self._repos
        repos: list[Path] = []
        if self.snapshot_root and self.snapshot_root.is_dir():
            if (self.snapshot_root / "objects").is_dir():
                repos.append(self.snapshot_root)
            else:
                for project in self.snapshot_root.iterdir():
                    if not project.is_dir():
                        continue
                    for candidate in project.iterdir():
                        if candidate.is_dir() and (candidate / "objects").is_dir():
                            repos.append(candidate)
        # Project-specific repos first, global as a fallback.
        unique: list[Path] = []
        seen: set[str] = set()
        for repo in sorted(repos, key=lambda item: ("global" in item.parts, str(item))):
            key = os.path.normcase(str(repo.resolve()))
            if key not in seen:
                seen.add(key)
                unique.append(repo)
        self._repos = unique
        return unique

    def _tree_exists(self, repo: Path, tree: str) -> bool:
        if not _TREE_RE.fullmatch(tree):
            return False
        try:
            proc = self._run(repo, "cat-file", "-e", f"{tree}^{{tree}}")
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    def resolve(self, session: Session, turn: Turn) -> SnapshotPair | None:
        before = turn.snapshot_before
        after = turn.snapshot_after
        if not before or not after or before.tree == after.tree:
            return None
        if not self.git:
            return None
        # Tree hashes can repeat across projects with identical contents.  The
        # worktree is session-specific, so never share a resolved pair blindly.
        key = (session.id, before.tree, after.tree)
        if key in self._resolved:
            return self._resolved[key]

        candidates: list[Path] = []
        if before.repo and before.repo.is_dir():
            candidates.append(before.repo)
        if self.snapshot_root and self.snapshot_root.is_dir() and session.project_id:
            project_root = self.snapshot_root / session.project_id
            if project_root.is_dir():
                candidates.extend(
                    child
                    for child in project_root.iterdir()
                    if child.is_dir() and (child / "objects").is_dir()
                )
        candidates.extend(self._repo_dirs())

        found: SnapshotPair | None = None
        seen: set[str] = set()
        for repo in candidates:
            key_repo = os.path.normcase(str(repo.resolve()))
            if key_repo in seen:
                continue
            seen.add(key_repo)
            if self._tree_exists(repo, before.tree) and self._tree_exists(repo, after.tree):
                worktree = before.worktree or after.worktree or session.directory
                if worktree is None:
                    worktree = self._repo_worktree(repo)
                if worktree is None:
                    worktree = session.directory
                if worktree is None:
                    continue
                found = SnapshotPair(
                    repo=repo,
                    before=before.tree,
                    after=after.tree,
                    worktree=worktree,
                )
                break

        self._resolved[key] = found
        return found

    def _repo_worktree(self, repo: Path) -> Path | None:
        try:
            proc = self._run(repo, "config", "--get", "core.worktree")
        except (OSError, subprocess.SubprocessError):
            return None
        value = proc.stdout.decode("utf-8", errors="replace").strip()
        if not value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = (repo / path).resolve()
        return path

    # --------------------------------------------------------------- changes
    def changes_for_turn(self, session: Session, turn: Turn) -> list[FileChange]:
        key = (session.id, turn.id)
        cached = self._changes.get(key)
        if cached is not None:
            return cached

        pair = self.resolve(session, turn)
        if pair is None:
            self._changes[key] = list(turn.file_changes)
            return self._changes[key]

        proc = self._run(
            pair.repo,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--name-status",
            "-z",
            pair.before,
            pair.after,
            "--",
        )
        if proc.returncode != 0:
            self._changes[key] = list(turn.file_changes)
            return self._changes[key]

        status_by_path: dict[str, FileStatus] = {}
        fields = proc.stdout.split(b"\0")
        index = 0
        while index + 1 < len(fields):
            raw_status = fields[index].decode("utf-8", errors="replace")
            raw_path = fields[index + 1]
            index += 2
            if not raw_status or not raw_path:
                continue
            code = raw_status[0].upper()
            status = {
                "A": FileStatus.ADDED,
                "M": FileStatus.MODIFIED,
                "D": FileStatus.DELETED,
                "R": FileStatus.RENAMED,
                "C": FileStatus.RENAMED,
                "T": FileStatus.MODIFIED,
            }.get(code, FileStatus.UNKNOWN)
            path = raw_path.decode("utf-8", errors="replace")
            status_by_path[path] = status

        numstat: dict[str, tuple[int | None, int | None]] = {}
        proc_numstat = self._run(
            pair.repo,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            "--numstat",
            pair.before,
            pair.after,
            "--",
        )
        if proc_numstat.returncode == 0:
            for line in proc_numstat.stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                add_raw, del_raw, path = parts
                additions = int(add_raw) if add_raw.isdigit() else None
                deletions = int(del_raw) if del_raw.isdigit() else None
                numstat[path] = (additions, deletions)

        changes: list[FileChange] = []
        known: set[str] = set()
        for path, status in status_by_path.items():
            additions, deletions = numstat.get(path, (None, None))
            changes.append(
                FileChange(
                    path=path,
                    status=status,
                    additions=additions,
                    deletions=deletions,
                )
            )
            known.add(path)

        # Keep tool-derived entries for files that git did not report (e.g. a
        # custom tool writing outside the snapshot or an older partial session).
        for change in turn.file_changes:
            if change.path not in known:
                changes.append(change)
                known.add(change.path)

        self._changes[key] = changes
        return changes

    def diff_text(self, session: Session, turn: Turn, path: str | None = None) -> str:
        pair = self.resolve(session, turn)
        if pair is not None:
            args = [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--unified=3",
                pair.before,
                pair.after,
                "--",
            ]
            if path:
                safe = self._safe_relative(path)
                if safe is None:
                    return "Refusing to render a path outside the worktree."
                args.append(safe)
            proc = self._run(pair.repo, *args)
            data = proc.stdout[:_MAX_DIFF_BYTES]
            text = data.decode("utf-8", errors="replace")
            if proc.returncode != 0:
                return text or proc.stderr.decode("utf-8", errors="replace")
            return text or "No diff for this file."

        chunks: list[str] = []
        if path:
            for change in turn.file_changes:
                if change.path == path and change.diff:
                    chunks.append(change.diff)
        else:
            for change in turn.file_changes:
                if change.diff:
                    chunks.append(f"--- {change.path}\n{change.diff}")
        return "\n".join(chunks) or "No diff available for this turn."

    # -------------------------------------------------------------- rollback
    def plan(
        self,
        session: Session,
        turn: Turn,
        selected_paths: Iterable[str],
    ) -> list[RollbackFile]:
        selected = {self._safe_relative(path) for path in selected_paths}
        selected.discard(None)
        pair = self.resolve(session, turn)
        changes = self.changes_for_turn(session, turn)
        plan: list[RollbackFile] = []

        for change in changes:
            safe_path = self._safe_relative(change.path)
            if safe_path is None or safe_path not in selected:
                continue
            if pair is None:
                plan.append(
                    RollbackFile(
                        change=change,
                        reason="No snapshot pair is available for this turn.",
                    )
                )
                continue

            worktree = self._safe_worktree(pair.worktree)
            if worktree is None:
                plan.append(
                    RollbackFile(
                        change=change,
                        reason="Session worktree is unavailable.",
                    )
                )
                continue

            before_bytes = self._blob(pair.repo, pair.before, safe_path)
            after_bytes = self._blob(pair.repo, pair.after, safe_path)
            if before_bytes is None and after_bytes is None:
                plan.append(
                    RollbackFile(
                        change=change,
                        reason="File is not present in either snapshot.",
                    )
                )
                continue

            target = worktree / Path(safe_path)
            unsafe = self._drift_reason(target, worktree, after_bytes)
            if unsafe:
                plan.append(
                    RollbackFile(
                        change=change,
                        reason=unsafe,
                        old_content=before_bytes,
                    )
                )
                continue

            plan.append(
                RollbackFile(
                    change=change,
                    action="restore" if before_bytes is not None else "delete",
                    safe=True,
                    old_content=before_bytes,
                )
            )

        return plan

    def apply(
        self,
        session: Session,
        turn: Turn,
        selected_paths: Iterable[str],
    ) -> RollbackResult:
        result = RollbackResult()
        plan = self.plan(session, turn, selected_paths)
        if not plan:
            result.messages.append("No files selected for rollback.")
            return result

        unsafe = [item for item in plan if not item.safe]
        if unsafe:
            result.skipped = unsafe
            result.messages.append(
                "Rollback blocked: one or more files changed after this turn. "
                "Deselect drifted files or inspect the diff first."
            )
            return result

        pair = self.resolve(session, turn)
        if pair is None:
            result.messages.append("No snapshot repository is available.")
            return result
        worktree = self._safe_worktree(pair.worktree)
        if worktree is None:
            result.messages.append("Session worktree is unavailable.")
            return result

        timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        safe_session = _path_component(session.id, "session")
        backup_dir = self.backup_root / timestamp / safe_session
        manifest: dict[str, object] = {
            "session_id": session.id,
            "turn_id": turn.id,
            "worktree": str(worktree),
            "created_at": datetime.now(UTC).isoformat(),
            "files": [],
        }

        for item in plan:
            safe_path = self._safe_relative(item.change.path)
            if safe_path is None:
                item.safe = False
                item.reason = "Unsafe path."
                result.skipped.append(item)
                continue

            target = worktree / Path(safe_path)
            if target.is_symlink():
                item.safe = False
                item.reason = "Refusing to overwrite a symlink."
                result.skipped.append(item)
                continue

            if target.exists():
                backup_target = backup_dir / Path(safe_path)
                backup_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup_target)
                current_hash = _file_hash(target)
            else:
                backup_target = None
                current_hash = None

            file_manifest = {
                "path": safe_path,
                "action": item.action,
                "status": item.change.status.value,
                "backup": str(backup_target) if backup_target else None,
                "before_hash": current_hash,
            }
            cast_files = manifest["files"]
            if isinstance(cast_files, list):
                cast_files.append(file_manifest)

            try:
                if item.action == "restore" and item.old_content is not None:
                    mode = target.stat().st_mode if target.exists() else None
                    _atomic_write(target, item.old_content, mode)
                elif item.action == "delete":
                    if target.exists():
                        target.unlink()
                else:
                    item.safe = False
                    item.reason = "Unsupported rollback action."
                    result.skipped.append(item)
                    continue
            except OSError as exc:
                item.safe = False
                item.reason = f"Could not write file: {exc}"
                result.skipped.append(item)
                continue

            result.applied.append(item.change)

        if result.applied:
            backup_dir.mkdir(parents=True, exist_ok=True)
            (backup_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            result.backup_dir = backup_dir
            result.messages.append(
                f"Restored {len(result.applied)} file(s). Backup: {backup_dir}"
            )
        else:
            result.messages.append("Nothing was changed.")
        return result

    # --------------------------------------------------------------- helpers
    def _blob(self, repo: Path, tree: str, path: str) -> bytes | None:
        if not _TREE_RE.fullmatch(tree):
            return None
        try:
            proc = self._run(repo, "cat-file", "blob", f"{tree}:{path}")
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout

    def _drift_reason(
        self,
        target: Path,
        worktree: Path,
        after_bytes: bytes | None,
    ) -> str | None:
        if target.is_symlink():
            return "Refusing to touch a symlink."
        try:
            resolved = target.resolve(strict=False)
            resolved.relative_to(worktree)
        except (OSError, ValueError):
            return "Path escapes the project worktree."
        if after_bytes is None:
            if target.exists():
                return "File exists now but was absent after this turn (drift)."
            return None
        if not target.is_file():
            return "File is missing or is not a regular file (drift)."
        try:
            if target.read_bytes() != after_bytes:
                return "File changed after this turn (drift)."
        except OSError as exc:
            return f"Could not read current file: {exc}"
        return None

    def _safe_worktree(self, worktree: Path) -> Path | None:
        try:
            resolved = worktree.expanduser().resolve(strict=False)
        except OSError:
            return None
        return resolved if resolved.is_dir() else None

    @staticmethod
    def _safe_relative(raw: str) -> str | None:
        if not isinstance(raw, str):
            return None
        value = raw.replace("\\", "/").strip()
        if not value or "\x00" in value:
            return None
        if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
            return None
        parts = [part for part in value.split("/") if part not in ("", ".")]
        if not parts or any(part == ".." for part in parts):
            return None
        if parts[0].lower() == ".git":
            return None
        return "/".join(parts)


def _path_component(value: str, fallback: str) -> str:
    """Turn an arbitrary id into one safe path component (no traversal)."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._-")
    return cleaned[:80] or fallback


def _file_hash(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write(path: Path, content: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_path = tempfile.mkstemp(dir=path.parent, prefix=".agent-pulse-")
    temp_path = Path(raw_path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
