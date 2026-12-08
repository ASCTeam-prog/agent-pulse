"""Agent sources: OpenCode SQLite (v2 + legacy v1) and a deterministic demo."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from .models import (
    AgentStep,
    Capabilities,
    FileChange,
    FileStatus,
    Session,
    SessionStatus,
    SnapshotRef,
    SourceName,
    StepKind,
    StepStatus,
    ToolKind,
    Turn,
    Usage,
    canonical_tool,
    epoch_ms,
    first_line,
    truncate_output,
    utc_now,
)


class Source(Protocol):
    """Adapter boundary for OpenCode, demo, and future Claude Code/Cursor parsers.

    A P1/P2 adapter only needs to return the shared models: sessions and turns
    with steps, usage, file changes, and (where available) snapshot references.
    The TUI does not depend on a specific agent's database format.
    """

    name: str
    snapshot_root: Path | None

    def sessions(self, limit: int = 100) -> list[Session]: ...

    def turns(self, session: Session) -> list[Turn]: ...

    def capabilities(self, session: Session) -> Capabilities: ...


def opencode_data_roots() -> list[Path]:
    """Likely OpenCode data roots, in priority order."""
    roots: list[Path] = []

    def add(path: Path | str | None) -> None:
        if not path:
            return
        candidate = Path(path).expanduser()
        if candidate not in roots:
            roots.append(candidate)

    add(os.environ.get("OPENCODE_DATA_DIR"))
    add(os.environ.get("XDG_DATA_HOME") and Path(os.environ["XDG_DATA_HOME"]) / "opencode")
    add(Path.home() / ".local" / "share" / "opencode")
    if sys.platform == "darwin":
        add(Path.home() / "Library" / "Application Support" / "opencode")
    if sys.platform == "win32":
        add(os.environ.get("LOCALAPPDATA") and Path(os.environ["LOCALAPPDATA"]) / "opencode")
        add(os.environ.get("APPDATA") and Path(os.environ["APPDATA"]) / "opencode")
    return roots


def discover_opencode() -> OpenCodeSQLiteSource | None:
    for root in opencode_data_roots():
        db = root / "opencode.db"
        if db.is_file():
            return OpenCodeSQLiteSource(db, snapshot_root=root / "snapshot")
    return None


def discover_source() -> Source | None:
    source = discover_opencode()
    return source


def _loads(raw: Any, default: Any = None) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _model_label(value: Any) -> str | None:
    data = _loads(value, value)
    if isinstance(data, dict):
        model_id = data.get("id") or data.get("modelID") or data.get("model")
        provider = data.get("providerID") or data.get("provider")
        if model_id and provider:
            return f"{provider}/{model_id}"
        if model_id:
            return str(model_id)
        return None
    if isinstance(data, str) and data.strip():
        return data.strip()
    return None


def _usage_from_tokens(tokens: Any, cost: Any = 0.0) -> Usage:
    if not isinstance(tokens, dict):
        return Usage(cost=_as_float(cost))
    cache = tokens.get("cache")
    if isinstance(cache, dict):
        cache_read = _as_int(cache.get("read") or cache.get("input"))
        cache_write = _as_int(cache.get("write") or cache.get("output"))
    else:
        cache_read = _as_int(cache)
        cache_write = 0
    return Usage(
        input_tokens=_as_int(tokens.get("input")),
        output_tokens=_as_int(tokens.get("output")),
        reasoning_tokens=_as_int(tokens.get("reasoning")),
        cache_read=cache_read,
        cache_write=cache_write,
        cost=_as_float(cost),
    )


def _status_from_state(state: dict[str, Any]) -> StepStatus:
    status = str(state.get("status") or "").lower()
    if status in {"running", "pending", "in_progress", "working"}:
        return StepStatus.RUNNING
    if status in {"error", "failed", "failure"}:
        return StepStatus.ERROR
    if status in {"cancelled", "canceled", "aborted"}:
        return StepStatus.CANCELLED
    if state.get("error"):
        return StepStatus.ERROR
    metadata = state.get("metadata")
    if isinstance(metadata, dict):
        exit_code = metadata.get("exit", metadata.get("exit_code"))
        if isinstance(exit_code, (int, float)) and exit_code != 0:
            return StepStatus.ERROR
    return StepStatus.OK


def _output_from_state(state: dict[str, Any]) -> str:
    for key in ("output", "content", "stdout"):
        value = state.get(key)
        if value not in (None, "", [], {}):
            return truncate_output(value)
    metadata = state.get("metadata")
    if isinstance(metadata, dict):
        for key in ("output", "stdout", "content"):
            value = metadata.get(key)
            if value not in (None, "", [], {}):
                return truncate_output(value)
    return ""


def _error_from_state(state: dict[str, Any]) -> str | None:
    error = state.get("error")
    if error:
        return truncate_output(error)
    metadata = state.get("metadata")
    if isinstance(metadata, dict):
        exit_code = metadata.get("exit", metadata.get("exit_code"))
        if isinstance(exit_code, (int, float)) and exit_code != 0:
            output = _output_from_state(state)
            return first_line(output, 300) or f"exit {int(exit_code)}"
    return None


def _time_bounds(*values: Any) -> tuple[int | None, int | None]:
    starts: list[int] = []
    ends: list[int] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        start = value.get("start") or value.get("created") or value.get("firstToken")
        end = value.get("end") or value.get("completed") or value.get("updated")
        if isinstance(start, (int, float)) and start > 0:
            starts.append(int(start))
        if isinstance(end, (int, float)) and end > 0:
            ends.append(int(end))
    start = min(starts) if starts else None
    end = max(ends) if ends else None
    return start, end


def _duration_ms(*values: Any) -> int | None:
    start, end = _time_bounds(*values)
    if start is not None and end is not None and end >= start:
        return end - start
    return None


def _timestamp(value: Any, fallback: Any = None) -> Any:
    if isinstance(value, dict):
        candidate = value.get("start") or value.get("created") or value.get("time")
        return epoch_ms(candidate, fallback)
    if isinstance(value, (int, float)):
        return epoch_ms(value, fallback)
    return fallback


def _display_path(value: Any, directory: Path | None) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    raw = value.strip()
    normalized = raw.replace("\\", "/")
    if directory is not None:
        try:
            candidate = Path(raw)
            if candidate.is_absolute():
                return candidate.resolve().relative_to(directory.expanduser().resolve()).as_posix()
        except (OSError, ValueError):
            pass
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _change_path(value: Any, directory: Path | None) -> str | None:
    path = _display_path(value, directory)
    return path or None


def _input_from_state(state: dict[str, Any]) -> dict[str, Any] | None:
    value = state.get("input")
    if isinstance(value, dict):
        return value
    parsed = _loads(value)
    return parsed if isinstance(parsed, dict) else None


class OpenCodeSQLiteSource:
    name = SourceName.OPENCODE.value

    def __init__(self, db_path: Path, snapshot_root: Path | None = None) -> None:
        self.db_path = db_path.expanduser()
        self.snapshot_root = snapshot_root.expanduser() if snapshot_root else None
        self._columns_cache: dict[str, set[str]] = {}

    # --------------------------------------------------------------- plumbing
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        uri = f"file:{quote(self.db_path.resolve().as_posix(), safe='/:')}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=3.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 3000")
            connection.execute("PRAGMA query_only = ON")
            yield connection
        finally:
            connection.close()

    def _tables(self, connection: sqlite3.Connection) -> set[str]:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    def _columns(self, connection: sqlite3.Connection, table: str) -> set[str]:
        if table not in self._columns_cache:
            self._columns_cache[table] = {
                str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')
            }
        return self._columns_cache[table]

    @staticmethod
    def _column(columns: set[str], name: str, default: str = "NULL") -> str:
        return name if name in columns else default

    # ---------------------------------------------------------------- sessions
    def sessions(self, limit: int = 100) -> list[Session]:
        if not self.db_path.is_file():
            return []
        with self._connect() as connection:
            tables = self._tables(connection)
            if "session_v2" not in tables and "session" not in tables:
                return []

            project_worktrees: dict[str, Path] = {}
            if "project" in tables:
                try:
                    for row in connection.execute("SELECT id, worktree FROM project"):
                        if row["worktree"]:
                            project_worktrees[str(row["id"])] = Path(str(row["worktree"]))
                except sqlite3.Error:
                    pass

            rows: dict[str, tuple[str, sqlite3.Row]] = {}
            for table in ("session", "session_v2"):
                if table not in tables:
                    continue
                columns = self._columns(connection, table)
                sql = f"""
                    SELECT id,
                           {self._column(columns, "project_id")} AS project_id,
                           {self._column(columns, "parent_id")} AS parent_id,
                           {self._column(columns, "directory")} AS directory,
                           {self._column(columns, "title")} AS title,
                           {self._column(columns, "slug")} AS slug,
                           {self._column(columns, "agent")} AS agent,
                           {self._column(columns, "model")} AS model,
                           {self._column(columns, "cost", "0")} AS cost,
                           {self._column(columns, "tokens_input", "0")} AS tokens_input,
                           {self._column(columns, "tokens_output", "0")} AS tokens_output,
                           {self._column(columns, "tokens_reasoning", "0")} AS tokens_reasoning,
                           {self._column(columns, "tokens_cache_read", "0")} AS tokens_cache_read,
                           {self._column(columns, "tokens_cache_write", "0")} AS tokens_cache_write,
                           {self._column(columns, "time_created", "0")} AS time_created,
                           {self._column(columns, "time_updated", "0")} AS time_updated,
                           {self._column(columns, "time_archived")} AS time_archived
                    FROM {table}
                    ORDER BY time_updated DESC
                    LIMIT ?
                """
                try:
                    fetched = connection.execute(sql, (max(limit, 1),)).fetchall()
                except sqlite3.Error:
                    fetched = []
                for row in fetched:
                    sid = str(row["id"])
                    if table == "session_v2" or sid not in rows:
                        rows[sid] = (table, row)

            running = self._running_session_ids(connection, tables)
            turn_counts = self._turn_counts(connection, tables)
            now = utc_now()
            result: list[Session] = []
            for sid, (_table, row) in rows.items():
                updated = epoch_ms(row["time_updated"])
                created = epoch_ms(row["time_created"], updated)
                archived = row["time_archived"] is not None
                running_here = sid in running
                age_seconds = max(0.0, (now - updated).total_seconds())
                if archived:
                    status = SessionStatus.ARCHIVED
                elif running_here or age_seconds <= 120:
                    status = SessionStatus.LIVE
                elif age_seconds <= 1800:
                    status = SessionStatus.IDLE
                else:
                    status = SessionStatus.DONE

                directory_raw = row["directory"]
                directory = Path(str(directory_raw)) if directory_raw else None
                if directory is None:
                    directory = project_worktrees.get(str(row["project_id"] or ""))
                project_id = str(row["project_id"]) if row["project_id"] else None
                title = (row["title"] or "").strip()
                if not title:
                    title = (row["slug"] or "").strip() or "Untitled session"
                model = _model_label(row["model"])
                usage = Usage(
                    input_tokens=_as_int(row["tokens_input"]),
                    output_tokens=_as_int(row["tokens_output"]),
                    reasoning_tokens=_as_int(row["tokens_reasoning"]),
                    cache_read=_as_int(row["tokens_cache_read"]),
                    cache_write=_as_int(row["tokens_cache_write"]),
                    cost=_as_float(row["cost"]),
                )
                capabilities = self.capabilities_for_project()
                result.append(
                    Session(
                        id=sid,
                        source=self.name,
                        title=title,
                        directory=directory,
                        created_at=created,
                        updated_at=updated,
                        status=status,
                        project_id=project_id,
                        parent_id=str(row["parent_id"]) if row["parent_id"] else None,
                        agent=str(row["agent"]) if row["agent"] else None,
                        models=(model,) if model else (),
                        usage=usage,
                        turn_count=turn_counts.get(sid, 0),
                        capabilities=capabilities,
                        archived=archived,
                    )
                )

            result.sort(key=lambda item: item.updated_at, reverse=True)
            return result[:limit]

    def capabilities_for_project(self) -> Capabilities:
        snapshots = bool(self.snapshot_root and self.snapshot_root.is_dir())
        return Capabilities(
            snapshots=snapshots,
            rollback=snapshots,
            usage=True,
            live=True,
            subagents=True,
        )

    def capabilities(self, session: Session) -> Capabilities:
        return session.capabilities

    def _running_session_ids(
        self, connection: sqlite3.Connection, tables: set[str]
    ) -> set[str]:
        running: set[str] = set()
        if "session_part" in tables:
            try:
                for row in connection.execute(
                    "SELECT session_id, data FROM session_part "
                    "WHERE data LIKE '%\"running\"%' OR data LIKE '%\"pending\"%'"
                ):
                    data = _loads(row["data"], {})
                    state = data.get("state") if isinstance(data, dict) else None
                    if isinstance(state, dict) and _status_from_state(state) is StepStatus.RUNNING:
                        running.add(str(row["session_id"]))
            except sqlite3.Error:
                pass
        if "part" in tables:
            try:
                for row in connection.execute(
                    "SELECT session_id, data FROM part "
                    "WHERE data LIKE '%\"running\"%' OR data LIKE '%\"pending\"%'"
                ):
                    data = _loads(row["data"], {})
                    state = data.get("state") if isinstance(data, dict) else None
                    if isinstance(state, dict) and _status_from_state(state) is StepStatus.RUNNING:
                        running.add(str(row["session_id"]))
            except sqlite3.Error:
                pass
        return running

    def _turn_counts(
        self, connection: sqlite3.Connection, tables: set[str]
    ) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in ("message", "session_message"):
            if table not in tables:
                continue
            try:
                for row in connection.execute(
                    f"SELECT session_id, COUNT(*) AS n FROM {table} GROUP BY session_id"
                ):
                    sid = str(row["session_id"])
                    counts[sid] = max(counts.get(sid, 0), int(row["n"]))
            except sqlite3.Error:
                pass
        return counts

    # ------------------------------------------------------------------ turns
    def turns(self, session: Session) -> list[Turn]:
        if not self.db_path.is_file():
            return []
        with self._connect() as connection:
            tables = self._tables(connection)
            v2_turns: list[Turn] = []
            if "session_message" in tables:
                v2_turns = self._load_v2(connection, session)
            if v2_turns:
                has_real = any(
                    step.kind is not StepKind.USER for turn in v2_turns for step in turn.steps
                )
                if has_real:
                    return v2_turns
            v1_turns: list[Turn] = []
            if "message" in tables and "part" in tables:
                v1_turns = self._load_v1(connection, session)
            return v1_turns or v2_turns

    def _load_v2(self, connection: sqlite3.Connection, session: Session) -> list[Turn]:
        try:
            messages = connection.execute(
                "SELECT id, seq, time_created, data FROM session_message "
                "WHERE session_id = ? ORDER BY seq, time_created",
                (session.id,),
            ).fetchall()
        except sqlite3.Error:
            return []
        if not messages:
            return []

        try:
            live_rows = connection.execute(
                "SELECT message_id, ordinal, type, call_id, data FROM session_part "
                "WHERE session_id = ? ORDER BY message_id, ordinal",
                (session.id,),
            ).fetchall()
        except sqlite3.Error:
            live_rows = []
        live_by_message: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in live_rows:
            live_by_message[str(row["message_id"])].append(row)

        turns: list[Turn] = []
        turn_index = 0
        for message in messages:
            data = _loads(message["data"], {})
            if not isinstance(data, dict):
                continue
            mid = str(message["id"])
            timestamp = epoch_ms(message["time_created"])
            is_user = "text" in data and "content" not in data and "tokens" not in data
            is_compaction = "summary" in data or (
                "status" in data and "content" not in data and "tokens" not in data
            )
            model = _model_label(data.get("model")) or _model_label(data.get("modelID"))
            live = live_by_message.get(mid, [])
            steps: list[AgentStep] = []
            seen_tools: dict[str, AgentStep] = {}

            if is_user:
                text = truncate_output(data.get("text"))
                step = AgentStep(
                    id=f"{mid}:user",
                    session_id=session.id,
                    turn_id=mid,
                    seq=0,
                    timestamp=timestamp,
                    kind=StepKind.USER,
                    title=first_line(text) or "User message",
                    output=text,
                    model=model,
                )
                steps.append(step)
            elif is_compaction:
                summary = truncate_output(data.get("summary"))
                status = str(data.get("status") or "compaction")
                step = AgentStep(
                    id=f"{mid}:compaction",
                    session_id=session.id,
                    turn_id=mid,
                    seq=0,
                    timestamp=timestamp,
                    kind=StepKind.COMPACTION,
                    title=f"Context {status}",
                    output=summary,
                    model=model,
                )
                steps.append(step)
            else:
                content = data.get("content")
                if isinstance(content, list) and content:
                    for index, item in enumerate(content):
                        if not isinstance(item, dict):
                            continue
                        step = self._step_from_item(
                            item,
                            session_id=session.id,
                            turn_id=mid,
                            step_id=f"{mid}:{index}",
                            seq=index,
                            fallback_ts=timestamp,
                            directory=session.directory,
                            model=model,
                        )
                        if step is None:
                            continue
                        if step.call_id:
                            seen_tools[step.call_id] = step
                        steps.append(step)

                if live:
                    for row in live:
                        item = _loads(row["data"], {})
                        if not isinstance(item, dict):
                            continue
                        live_step = self._step_from_item(
                            item,
                            session_id=session.id,
                            turn_id=mid,
                            step_id=f"{mid}:live:{row['ordinal']}",
                            seq=len(steps),
                            fallback_ts=timestamp,
                            directory=session.directory,
                            model=model,
                        )
                        if live_step is None:
                            continue
                        existing = seen_tools.get(live_step.call_id or "")
                        if existing is not None:
                            if live_step.status is StepStatus.RUNNING or live_step.output:
                                existing.status = live_step.status
                                existing.output = live_step.output or existing.output
                                existing.error = live_step.error or existing.error
                                existing.duration_ms = (
                                    live_step.duration_ms or existing.duration_ms
                                )
                            continue
                        if content and live_step.kind is not StepKind.TOOL:
                            continue
                        if live_step.call_id:
                            seen_tools[live_step.call_id] = live_step
                        steps.append(live_step)

                if not steps:
                    steps.append(
                        AgentStep(
                            id=f"{mid}:waiting",
                            session_id=session.id,
                            turn_id=mid,
                            seq=0,
                            timestamp=timestamp,
                            kind=StepKind.TEXT,
                            title="Waiting for model…",
                            status=StepStatus.RUNNING,
                            model=model,
                        )
                    )

            turn_index += 1
            usage = _usage_from_tokens(data.get("tokens"), data.get("cost"))
            before, after = _snapshots_from_v2(data)
            turn = Turn(
                id=mid,
                session_id=session.id,
                index=turn_index,
                timestamp=timestamp,
                steps=[],
                usage=usage,
                model=model,
                snapshot_before=before,
                snapshot_after=after,
            )
            for step in steps:
                turn.add_step(step)
            self._attach_tool_changes(turn, session.directory)
            turns.append(turn)
        return turns

    def _step_from_item(
        self,
        item: dict[str, Any],
        *,
        session_id: str,
        turn_id: str,
        step_id: str,
        seq: int,
        fallback_ts: Any,
        directory: Path | None,
        model: str | None,
    ) -> AgentStep | None:
        item_type = str(item.get("type") or "").lower()
        timestamp = _timestamp(item.get("time"), fallback_ts)
        if item_type == "reasoning":
            text = truncate_output(item.get("text"))
            return AgentStep(
                id=step_id,
                session_id=session_id,
                turn_id=turn_id,
                seq=seq,
                timestamp=timestamp,
                kind=StepKind.THINKING,
                title=first_line(text) or "Thinking",
                output=text,
                model=model,
            )
        if item_type == "text":
            text = truncate_output(item.get("text"))
            return AgentStep(
                id=step_id,
                session_id=session_id,
                turn_id=turn_id,
                seq=seq,
                timestamp=timestamp,
                kind=StepKind.TEXT,
                title=first_line(text) or "Assistant text",
                output=text,
                model=model,
            )
        if item_type == "tool":
            state = item.get("state")
            if not isinstance(state, dict):
                state = {}
            tool_name = str(item.get("tool") or item.get("name") or "")
            tool = canonical_tool(tool_name)
            input_data = _input_from_state(state)
            status = _status_from_state(state)
            output = _output_from_state(state)
            error = _error_from_state(state)
            duration = _duration_ms(state.get("time"), item.get("time"))
            return AgentStep(
                id=step_id,
                session_id=session_id,
                turn_id=turn_id,
                seq=seq,
                timestamp=timestamp,
                kind=StepKind.TOOL,
                tool=tool,
                tool_name_raw=tool_name or None,
                call_id=str(item.get("id") or item.get("callID") or "") or None,
                title=self._tool_title(tool, input_data, state, directory),
                status=status,
                duration_ms=duration,
                input=input_data,
                output=output,
                error=error,
                model=model,
            )
        if item_type == "patch":
            files = item.get("files")
            changes = self._changes_from_files(files, directory)
            return AgentStep(
                id=step_id,
                session_id=session_id,
                turn_id=turn_id,
                seq=seq,
                timestamp=timestamp,
                kind=StepKind.PATCH,
                title=f"{len(changes)} file(s) changed",
                output="\n".join(change.path for change in changes),
                model=model,
            )
        if item_type == "compaction":
            return AgentStep(
                id=step_id,
                session_id=session_id,
                turn_id=turn_id,
                seq=seq,
                timestamp=timestamp,
                kind=StepKind.COMPACTION,
                title="Context compacted",
                model=model,
            )
        text = truncate_output(item.get("text") or item.get("content"))
        if not text:
            return None
        return AgentStep(
            id=step_id,
            session_id=session_id,
            turn_id=turn_id,
            seq=seq,
            timestamp=timestamp,
            kind=StepKind.TEXT,
            title=first_line(text) or "Message",
            output=text,
            model=model,
        )

    def _load_v1(self, connection: sqlite3.Connection, session: Session) -> list[Turn]:
        try:
            messages = connection.execute(
                "SELECT id, time_created, data FROM message "
                "WHERE session_id = ? ORDER BY time_created",
                (session.id,),
            ).fetchall()
        except sqlite3.Error:
            return []
        if not messages:
            return []
        try:
            part_rows = connection.execute(
                "SELECT message_id, id, time_created, data FROM part "
                "WHERE session_id = ? ORDER BY time_created",
                (session.id,),
            ).fetchall()
        except sqlite3.Error:
            part_rows = []
        parts_by_message: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in part_rows:
            parts_by_message[str(row["message_id"])].append(row)

        turns: list[Turn] = []
        for turn_index, message in enumerate(messages, start=1):
            data = _loads(message["data"], {})
            if not isinstance(data, dict):
                continue
            mid = str(message["id"])
            timestamp = epoch_ms(message["time_created"])
            role = str(data.get("role") or "assistant")
            model = _model_label(data.get("modelID") or data.get("model"))
            parts = parts_by_message.get(mid, [])
            steps: list[AgentStep] = []
            changes: list[FileChange] = []
            usage = Usage()
            before: SnapshotRef | None = None
            after: SnapshotRef | None = None

            for index, part in enumerate(parts):
                part_data = _loads(part["data"], {})
                if not isinstance(part_data, dict):
                    continue
                ptype = str(part_data.get("type") or "").lower()
                if ptype == "step-start":
                    tree = part_data.get("snapshot")
                    if isinstance(tree, str) and tree:
                        before = before or SnapshotRef(tree=tree)
                    continue
                if ptype == "step-finish":
                    tree = part_data.get("snapshot")
                    if isinstance(tree, str) and tree:
                        after = SnapshotRef(tree=tree)
                    usage = usage + _usage_from_tokens(
                        part_data.get("tokens"), part_data.get("cost")
                    )
                    continue
                step = self._step_from_item(
                    part_data,
                    session_id=session.id,
                    turn_id=mid,
                    step_id=f"{mid}:{part['id'] or index}",
                    seq=index,
                    fallback_ts=epoch_ms(part["time_created"], timestamp),
                    directory=session.directory,
                    model=model,
                )
                if step is None:
                    continue
                if step.kind is StepKind.PATCH:
                    step_changes = self._changes_from_files(
                        part_data.get("files"), session.directory
                    )
                    changes.extend(step_changes)
                    step.title = f"{len(step_changes)} file(s) changed"
                steps.append(step)

            if not steps:
                text = truncate_output(data.get("summary") or data.get("text"))
                steps.append(
                    AgentStep(
                        id=f"{mid}:message",
                        session_id=session.id,
                        turn_id=mid,
                        seq=0,
                        timestamp=timestamp,
                        kind=StepKind.USER if role == "user" else StepKind.TEXT,
                        title=first_line(text)
                        or ("User message" if role == "user" else "Assistant message"),
                        output=text,
                        model=model,
                    )
                )
            turn = Turn(
                id=mid,
                session_id=session.id,
                index=turn_index,
                timestamp=timestamp,
                steps=[],
                usage=usage,
                model=model,
                snapshot_before=before,
                snapshot_after=after,
                file_changes=changes,
            )
            for step in steps:
                turn.add_step(step)
            self._attach_tool_changes(turn, session.directory)
            turns.append(turn)
        return turns

    # --------------------------------------------------------------- helpers
    def _tool_title(
        self,
        tool: ToolKind,
        input_data: dict[str, Any] | None,
        state: dict[str, Any],
        directory: Path | None,
    ) -> str:
        data = input_data or {}
        path = _display_path(
            data.get("filePath") or data.get("file_path") or data.get("path"),
            directory,
        )
        if tool is ToolKind.BASH:
            command = data.get("command") or data.get("cmd") or state.get("title")
            return first_line(str(command or "shell"), 110)
        if tool in (ToolKind.READ, ToolKind.EDIT, ToolKind.WRITE):
            return path or str(state.get("title") or tool.value)
        if tool is ToolKind.GREP:
            pattern = data.get("pattern") or data.get("query")
            return first_line(str(pattern or "search"), 100)
        if tool is ToolKind.WEB:
            query = data.get("query") or data.get("url")
            return first_line(str(query or "web"), 100)
        return first_line(str(state.get("title") or data.get("description") or tool.value), 110)

    def _changes_from_files(
        self, files: Any, directory: Path | None
    ) -> list[FileChange]:
        if not isinstance(files, list):
            return []
        changes: list[FileChange] = []
        seen: set[str] = set()
        for value in files:
            path = _change_path(value, directory)
            if path and path not in seen:
                seen.add(path)
                changes.append(FileChange(path=path, status=FileStatus.MODIFIED))
        return changes

    def _attach_tool_changes(self, turn: Turn, directory: Path | None) -> None:
        seen = {change.path for change in turn.file_changes}
        for step in turn.steps:
            if step.tool not in (ToolKind.EDIT, ToolKind.WRITE) or not step.input:
                continue
            raw = (
                step.input.get("filePath")
                or step.input.get("file_path")
                or step.input.get("path")
            )
            path = _change_path(raw, directory)
            if not path or path in seen:
                continue
            seen.add(path)
            status = FileStatus.ADDED if step.tool is ToolKind.WRITE else FileStatus.MODIFIED
            if step.input.get("oldString") == "":
                status = FileStatus.ADDED
            turn.file_changes.append(FileChange(path=path, status=status))

    def _snapshots_from_v2(
        self, data: dict[str, Any]
    ) -> tuple[SnapshotRef | None, SnapshotRef | None]:
        return _snapshots_from_v2(data)


def _snapshots_from_v2(
    data: dict[str, Any],
) -> tuple[SnapshotRef | None, SnapshotRef | None]:
    snapshot = data.get("snapshot")
    if not isinstance(snapshot, dict):
        return None, None
    start = snapshot.get("start")
    end = snapshot.get("end")
    before = SnapshotRef(tree=str(start)) if isinstance(start, str) and start else None
    after = SnapshotRef(tree=str(end)) if isinstance(end, str) and end else None
    return before, after


# ============================================================================
# Demo source
# ============================================================================


@dataclass(slots=True)
class _DemoStepSpec:
    step: AgentStep
    at: float
    duration: float
    final_status: StepStatus
    stream: str | None = None


@dataclass(slots=True)
class _DemoTurnSpec:
    turn: Turn
    at: float
    duration: float
    steps: list[_DemoStepSpec] = field(default_factory=list)


def _demo_step(
    *,
    session_id: str,
    turn_id: str,
    index: int,
    at: float,
    duration: float,
    timestamp: Any,
    kind: StepKind,
    title: str,
    status: StepStatus = StepStatus.OK,
    final_status: StepStatus | None = None,
    tool: ToolKind | None = None,
    tool_name_raw: str | None = None,
    input_data: dict[str, Any] | None = None,
    output: str | None = None,
    error: str | None = None,
    model: str | None = None,
    stream: str | None = None,
) -> _DemoStepSpec:
    step = AgentStep(
        id=f"{turn_id}:{index}",
        session_id=session_id,
        turn_id=turn_id,
        seq=index,
        timestamp=timestamp,
        kind=kind,
        title=title,
        status=status,
        tool=tool,
        tool_name_raw=tool_name_raw,
        input=input_data,
        output=output,
        error=error,
        model=model,
    )
    return _DemoStepSpec(
        step=step,
        at=at,
        duration=duration,
        final_status=final_status or status,
        stream=stream,
    )


def _fake_diff(path: str, added: list[str], removed: list[str] | None = None) -> str:
    removed = removed or []
    lines = [f"--- a/{path}", f"+++ b/{path}", "@@ -1,6 +1,9 @@"]
    lines.extend(f"-{line}" for line in removed)
    lines.extend(f"+{line}" for line in added)
    return "\n".join(lines)


class DemoSource:
    name = SourceName.DEMO.value
    snapshot_root = None

    def __init__(
        self,
        *,
        speed: float = 1.0,
        start_offset: float = 0.0,
    ) -> None:
        self.speed = max(0.05, speed)
        self.start_offset = max(0.0, start_offset)
        self._started = time.monotonic()
        self._wall_start = utc_now()
        self._live_specs = self._build_live_specs()
        self._idle_specs = self._build_idle_specs()
        self._live_session = self._build_session(
            "demo-live-auth",
            "Fix flaky auth test",
            Path.home() / "projects" / "aurora",
            self._live_specs,
        )
        self._idle_session = self._build_session(
            "demo-idle-cli",
            "Refactor CLI color pipeline",
            Path.home() / "projects" / "atlas",
            self._idle_specs,
        )

    # ------------------------------------------------------------- scheduling
    def _elapsed(self) -> float:
        return self.start_offset + (time.monotonic() - self._started) * self.speed

    def _live_total(self) -> float:
        return max((spec.at + spec.duration for spec in self._live_specs), default=1.0)

    def _specs_for(self, session_id: str) -> list[_DemoTurnSpec]:
        if session_id == self._live_session.id:
            return self._live_specs
        return self._idle_specs

    def _visible_turns(self, session_id: str, elapsed: float) -> list[Turn]:
        specs = self._specs_for(session_id)
        if session_id == self._idle_session.id:
            elapsed = 1_000_000.0
        turns: list[Turn] = []
        for spec in specs:
            if spec.at > elapsed:
                continue
            turn = copy.deepcopy(spec.turn)
            turn.steps = []
            for step_spec in spec.steps:
                if step_spec.at > elapsed:
                    continue
                step = copy.deepcopy(step_spec.step)
                progress = 1.0 if step_spec.duration <= 0 else min(
                    1.0, max(0.0, (elapsed - step_spec.at) / step_spec.duration)
                )
                step.duration_ms = int(progress * step_spec.duration * 1000)
                if progress < 1.0:
                    step.status = StepStatus.RUNNING
                    if step_spec.stream:
                        step.output = step_spec.stream[: int(len(step_spec.stream) * progress)]
                else:
                    step.status = step_spec.final_status
                turn.steps.append(step)
            if not turn.steps:
                continue
            progress = min(1.0, max(0.0, (elapsed - spec.at) / max(spec.duration, 0.01)))
            turn.usage = spec.turn.usage.scaled(progress)
            if any(step.status is StepStatus.RUNNING for step in turn.steps):
                turn.status = StepStatus.RUNNING
            elif any(step.status is StepStatus.ERROR for step in turn.steps):
                turn.status = StepStatus.ERROR
            else:
                turn.status = StepStatus.OK
            turns.append(turn)
        return turns

    def _build_session(
        self,
        session_id: str,
        title: str,
        directory: Path,
        specs: list[_DemoTurnSpec],
    ) -> Session:
        models: list[str] = []
        for spec in specs:
            if spec.turn.model and spec.turn.model not in models:
                models.append(spec.turn.model)
        return Session(
            id=session_id,
            source=self.name,
            title=title,
            directory=directory,
            created_at=self._wall_start,
            updated_at=self._wall_start,
            status=SessionStatus.LIVE,
            models=tuple(models),
            turn_count=len(specs),
            capabilities=Capabilities(
                snapshots=False,
                rollback=False,
                usage=True,
                live=True,
            ),
        )

    def sessions(self, limit: int = 100) -> list[Session]:
        elapsed = self._elapsed()
        live_turns = self._visible_turns(self._live_session.id, elapsed)
        live_usage = Usage()
        for turn in live_turns:
            live_usage = live_usage + turn.usage
        live = copy.deepcopy(self._live_session)
        live.usage = live_usage
        live.updated_at = self._wall_start
        if elapsed >= self._live_total() + 2:
            live.status = SessionStatus.IDLE
        elif elapsed >= self._live_total():
            live.status = SessionStatus.DONE
        else:
            live.status = SessionStatus.LIVE

        idle_turns = self._visible_turns(self._idle_session.id, elapsed)
        idle_usage = Usage()
        for turn in idle_turns:
            idle_usage = idle_usage + turn.usage
        idle = copy.deepcopy(self._idle_session)
        idle.usage = idle_usage
        idle.status = SessionStatus.IDLE
        idle.updated_at = utc_now()
        return [live, idle][:limit]

    def turns(self, session: Session) -> list[Turn]:
        elapsed = self._elapsed()
        return self._visible_turns(session.id, elapsed)

    def capabilities(self, session: Session) -> Capabilities:
        return session.capabilities

    # --------------------------------------------------------------- scenario
    def _build_live_specs(self) -> list[_DemoTurnSpec]:
        base = self._wall_start
        specs: list[_DemoTurnSpec] = []

        def ts(offset: float) -> Any:
            from datetime import timedelta

            return base + timedelta(seconds=offset)

        user_id = "demo-live-turn-1"
        user_at = 0.2
        user_step = _demo_step(
            session_id=self._live_session_id(),
            turn_id=user_id,
            index=0,
            at=user_at,
            duration=0.6,
            timestamp=ts(user_at),
            kind=StepKind.USER,
            title="User: fix the flaky auth test",
            output=(
                "Fix the flaky auth test. Check refresh-token handling "
                "and update the changelog."
            ),
        )
        specs.append(
            _DemoTurnSpec(
                turn=Turn(
                    id=user_id,
                    session_id=self._live_session_id(),
                    index=1,
                    timestamp=ts(user_at),
                    steps=[user_step.step],
                ),
                at=user_at,
                duration=0.8,
                steps=[user_step],
            )
        )

        t1 = "demo-live-turn-2"
        at1 = 1.2
        reasoning1 = (
            "I’ll start by reading the auth tests and the session store. "
            "The flake only appears when the refresh token is rotated twice "
            "inside the same second, so I’m checking the clock abstraction "
            "and the token comparison."
        )
        read_out = (
            "tests/test_auth.py\n"
            "  test_refresh_token_rotation\n"
            "  test_expired_token_is_rejected\n"
            "src/auth/session.py\n"
            "  refresh_token()\n"
            "  _token_deadline()\n"
        )
        grep_out = (
            "src/auth/session.py:42: if token.expires_at <= now:\n"
            "src/auth/session.py:88: rotated_at = clock.now()\n"
            "tests/test_auth.py:17: freeze_time(...)\n"
        )
        s1a = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t1,
            index=0,
            at=1.2,
            duration=2.2,
            timestamp=ts(1.2),
            kind=StepKind.THINKING,
            title="Reading auth flow",
            output=reasoning1,
            stream=reasoning1,
            model="claude-sonnet-4-5",
        )
        s1b = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t1,
            index=1,
            at=3.6,
            duration=0.8,
            timestamp=ts(3.6),
            kind=StepKind.TOOL,
            title="tests/test_auth.py",
            tool=ToolKind.READ,
            tool_name_raw="read",
            input_data={"filePath": "tests/test_auth.py"},
            output=read_out,
            model="claude-sonnet-4-5",
        )
        s1c = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t1,
            index=2,
            at=4.7,
            duration=1.0,
            timestamp=ts(4.7),
            kind=StepKind.TOOL,
            title="refresh_token",
            tool=ToolKind.GREP,
            tool_name_raw="grep",
            input_data={"pattern": "refresh_token|rotated_at"},
            output=grep_out,
            model="claude-sonnet-4-5",
        )
        s1d = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t1,
            index=3,
            at=6.0,
            duration=1.6,
            timestamp=ts(6.0),
            kind=StepKind.THINKING,
            title="Narrowing the race",
            output=(
                "The test freezes time between rotation and persistence. "
                "I’ll make the comparison monotonic and add a regression test "
                "around the boundary."
            ),
            stream=(
                "The test freezes time between rotation and persistence. "
                "I’ll make the comparison monotonic and add a regression test "
                "around the boundary."
            ),
            model="claude-sonnet-4-5",
        )
        specs.append(
            _DemoTurnSpec(
                turn=Turn(
                    id=t1,
                    session_id=self._live_session_id(),
                    index=2,
                    timestamp=ts(at1),
                    usage=Usage(
                        input_tokens=12_480,
                        output_tokens=1_240,
                        reasoning_tokens=820,
                        cache_read=18_400,
                        cost=0.031,
                    ),
                    model="claude-sonnet-4-5",
                ),
                at=at1,
                duration=6.7,
                steps=[s1a, s1b, s1c, s1d],
            )
        )

        t2 = "demo-live-turn-3"
        at2 = 8.4
        edit_diff = _fake_diff(
            "src/auth/session.py",
            [
                "def refresh_token(token, now=None):",
                "    current = now or clock.now()",
                "    if token.expires_at <= current:",
                "        return rotate(token, current)",
                "    return token",
            ],
            [
                "def refresh_token(token):",
                "    if token.expires_at <= clock.now():",
                "        return rotate(token)",
                "    return token",
            ],
        )
        test_out = (
            "============================= test session starts =============================\n"
            "collected 2 items\n\n"
            "tests/test_auth.py ..F                                                   [100%]\n\n"
            "=================================== FAILURES ===================================\n"
            "E   assert 1 == 2\n"
            "E   +  where 1 = len(events)\n"
        )
        s2a = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t2,
            index=0,
            at=8.4,
            duration=1.4,
            timestamp=ts(8.4),
            kind=StepKind.THINKING,
            title="Patching the comparison",
            output=(
                "I’ll make the caller pass a single clock value through "
                "rotation and persistence."
            ),
            stream=(
                "I’ll make the caller pass a single clock value through "
                "rotation and persistence."
            ),
            model="gpt-5-codex",
        )
        s2b = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t2,
            index=1,
            at=9.9,
            duration=1.1,
            timestamp=ts(9.9),
            kind=StepKind.TOOL,
            title="src/auth/session.py",
            tool=ToolKind.EDIT,
            tool_name_raw="edit",
            input_data={
                "filePath": "src/auth/session.py",
                "oldString": "if token.expires_at <= clock.now():",
                "newString": "if token.expires_at <= current:",
            },
            output="Applied edit.",
            model="gpt-5-codex",
        )
        s2c = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t2,
            index=2,
            at=11.6,
            duration=4.8,
            timestamp=ts(11.6),
            kind=StepKind.TOOL,
            title="pytest -q tests/test_auth.py",
            tool=ToolKind.BASH,
            tool_name_raw="bash",
            input_data={"command": "pytest -q tests/test_auth.py"},
            output=test_out,
            stream=test_out,
            status=StepStatus.ERROR,
            final_status=StepStatus.ERROR,
            error="exit 1",
            model="gpt-5-codex",
        )
        specs.append(
            _DemoTurnSpec(
                turn=Turn(
                    id=t2,
                    session_id=self._live_session_id(),
                    index=3,
                    timestamp=ts(at2),
                    usage=Usage(
                        input_tokens=18_900,
                        output_tokens=2_100,
                        reasoning_tokens=1_300,
                        cache_read=24_800,
                        cost=0.054,
                    ),
                    model="gpt-5-codex",
                    file_changes=[
                        FileChange(
                            path="src/auth/session.py",
                            status=FileStatus.MODIFIED,
                            additions=5,
                            deletions=4,
                            diff=edit_diff,
                        )
                    ],
                ),
                at=at2,
                duration=8.0,
                steps=[s2a, s2b, s2c],
            )
        )

        t3 = "demo-live-turn-4"
        at3 = 17.4
        test_fix = _fake_diff(
            "tests/test_auth.py",
            [
                "def test_refresh_token_rotation(freeze_time):",
                "    with freeze_time('2026-12-08T12:00:00Z'):",
                "        token = make_token(expires_in=0)",
                "        assert refresh_token(token).rotated_at == token.rotated_at",
            ],
            ["def test_refresh_token_rotation(freeze_time):"],
        )
        success_out = (
            "============================= test session starts =============================\n"
            "collected 2 items\n\n"
            "tests/test_auth.py ..                                                    [100%]\n\n"
            "2 passed in 0.31s\n"
        )
        s3a = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t3,
            index=0,
            at=17.4,
            duration=1.3,
            timestamp=ts(17.4),
            kind=StepKind.THINKING,
            title="Adding a boundary regression test",
            output=(
                "The failure is in the test setup, not the implementation. "
                "I’ll assert the rotation boundary explicitly and rerun the suite."
            ),
            stream=(
                "The failure is in the test setup, not the implementation. "
                "I’ll assert the rotation boundary explicitly and rerun the suite."
            ),
            model="claude-sonnet-4-5",
        )
        s3b = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t3,
            index=1,
            at=18.8,
            duration=1.1,
            timestamp=ts(18.8),
            kind=StepKind.TOOL,
            title="tests/test_auth.py",
            tool=ToolKind.EDIT,
            tool_name_raw="edit",
            input_data={
                "filePath": "tests/test_auth.py",
                "oldString": "def test_refresh_token_rotation(freeze_time):",
                "newString": "def test_refresh_token_rotation(freeze_time):",
            },
            output="Applied edit.",
            model="claude-sonnet-4-5",
        )
        s3c = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t3,
            index=2,
            at=20.2,
            duration=3.4,
            timestamp=ts(20.2),
            kind=StepKind.TOOL,
            title="pytest -q tests/test_auth.py",
            tool=ToolKind.BASH,
            tool_name_raw="bash",
            input_data={"command": "pytest -q tests/test_auth.py"},
            output="",
            stream=success_out,
            model="claude-sonnet-4-5",
        )
        s3d = _demo_step(
            session_id=self._live_session_id(),
            turn_id=t3,
            index=3,
            at=24.0,
            duration=1.2,
            timestamp=ts(24.0),
            kind=StepKind.TEXT,
            title="Auth fix verified",
            output=(
                "Tests pass. The refresh path now uses one clock value for "
                "the comparison and persistence, and the boundary case is covered."
            ),
            model="claude-sonnet-4-5",
        )
        specs.append(
            _DemoTurnSpec(
                turn=Turn(
                    id=t3,
                    session_id=self._live_session_id(),
                    index=4,
                    timestamp=ts(at3),
                    usage=Usage(
                        input_tokens=9_700,
                        output_tokens=900,
                        reasoning_tokens=550,
                        cache_read=12_200,
                        cost=0.022,
                    ),
                    model="claude-sonnet-4-5",
                    file_changes=[
                        FileChange(
                            path="tests/test_auth.py",
                            status=FileStatus.MODIFIED,
                            additions=4,
                            deletions=1,
                            diff=test_fix,
                        )
                    ],
                ),
                at=at3,
                duration=7.8,
                steps=[s3a, s3b, s3c, s3d],
            )
        )
        return specs

    def _build_idle_specs(self) -> list[_DemoTurnSpec]:
        base = self._wall_start
        specs: list[_DemoTurnSpec] = []
        t1 = "demo-idle-turn-1"
        s1 = _demo_step(
            session_id=self._idle_session_id(),
            turn_id=t1,
            index=0,
            at=0,
            duration=0.9,
            timestamp=base,
            kind=StepKind.USER,
            title="User: simplify the CLI color pipeline",
            output="Simplify the CLI color pipeline and keep the output stable in CI.",
        )
        s2 = _demo_step(
            session_id=self._idle_session_id(),
            turn_id=t1,
            index=1,
            at=0.9,
            duration=1.1,
            timestamp=base,
            kind=StepKind.TOOL,
            title="src/agent_pulse/cli.py",
            tool=ToolKind.READ,
            tool_name_raw="read",
            input_data={"filePath": "src/agent_pulse/cli.py"},
            output="from rich.console import Console\n...",
            model="claude-sonnet-4-5",
        )
        s3 = _demo_step(
            session_id=self._idle_session_id(),
            turn_id=t1,
            index=2,
            at=2.1,
            duration=1.0,
            timestamp=base,
            kind=StepKind.TEXT,
            title="CLI color refactor planned",
            output="The palette is already centralized. I’ll leave the public flags unchanged.",
            model="claude-sonnet-4-5",
        )
        specs.append(
            _DemoTurnSpec(
                turn=Turn(
                    id=t1,
                    session_id=self._idle_session_id(),
                    index=1,
                    timestamp=base,
                    usage=Usage(
                        input_tokens=5_100,
                        output_tokens=410,
                        reasoning_tokens=180,
                        cache_read=8_900,
                        cost=0.011,
                    ),
                    model="claude-sonnet-4-5",
                ),
                at=0,
                duration=3.2,
                steps=[s1, s2, s3],
            )
        )
        return specs

    def _live_session_id(self) -> str:
        return "demo-live-auth"

    def _idle_session_id(self) -> str:
        return "demo-idle-cli"


def _unused_iterable(values: Iterable[Any]) -> None:  # pragma: no cover - typing helper
    for _ in values:
        break
