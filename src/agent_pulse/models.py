"""Unified data model shared by every agent source and the Textual UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

MAX_OUTPUT_CHARS = 200_000


class SourceName(StrEnum):
    OPENCODE = "opencode"
    DEMO = "demo"
    CLAUDE = "claude"
    CURSOR = "cursor"


class SessionStatus(StrEnum):
    LIVE = "live"
    IDLE = "idle"
    DONE = "done"
    ERROR = "error"
    ARCHIVED = "archived"


class StepKind(StrEnum):
    USER = "user"
    THINKING = "thinking"
    TEXT = "text"
    TOOL = "tool"
    PATCH = "patch"
    ERROR = "error"
    COMPACTION = "compaction"
    SYSTEM = "system"


class StepStatus(StrEnum):
    RUNNING = "running"
    OK = "ok"
    ERROR = "error"
    CANCELLED = "cancelled"


class ToolKind(StrEnum):
    BASH = "bash"
    READ = "read"
    EDIT = "edit"
    WRITE = "write"
    GREP = "grep"
    WEB = "web"
    TASK = "task"
    OTHER = "other"


class FileStatus(StrEnum):
    ADDED = "A"
    MODIFIED = "M"
    DELETED = "D"
    RENAMED = "R"
    UNKNOWN = "?"


@dataclass(slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost: float = 0.0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.reasoning_tokens
            + self.cache_read
            + self.cache_write
        )

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            cost=self.cost + other.cost,
        )

    def scaled(self, factor: float) -> Usage:
        factor = max(0.0, min(1.0, factor))
        return Usage(
            input_tokens=int(self.input_tokens * factor),
            output_tokens=int(self.output_tokens * factor),
            reasoning_tokens=int(self.reasoning_tokens * factor),
            cache_read=int(self.cache_read * factor),
            cache_write=int(self.cache_write * factor),
            cost=round(self.cost * factor, 6),
        )


@dataclass(frozen=True, slots=True)
class SnapshotRef:
    """A git tree object stored by OpenCode's shadow snapshot repository."""

    tree: str
    repo: Path | None = None
    worktree: Path | None = None


@dataclass(slots=True)
class FileChange:
    path: str
    status: FileStatus = FileStatus.MODIFIED
    additions: int | None = None
    deletions: int | None = None
    diff: str | None = None

    @property
    def display_path(self) -> str:
        return self.path.replace("\\", "/")


@dataclass(slots=True)
class AgentStep:
    id: str
    session_id: str
    turn_id: str
    seq: int
    timestamp: datetime
    kind: StepKind
    title: str
    status: StepStatus = StepStatus.OK
    tool: ToolKind | None = None
    tool_name_raw: str | None = None
    call_id: str | None = None
    duration_ms: int | None = None
    input: dict[str, Any] | None = None
    output: str | None = None
    error: str | None = None
    model: str | None = None

    @property
    def label(self) -> str:
        if self.kind is StepKind.TOOL and self.tool is not None:
            return f"TOOL_CALL: {self.tool.value}"
        return self.kind.value.upper()


@dataclass(slots=True)
class Turn:
    """One assistant/user turn; the unit used by Safe Rollback."""

    id: str
    session_id: str
    index: int
    timestamp: datetime
    steps: list[AgentStep] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    model: str | None = None
    status: StepStatus = StepStatus.OK
    snapshot_before: SnapshotRef | None = None
    snapshot_after: SnapshotRef | None = None
    file_changes: list[FileChange] = field(default_factory=list)

    @property
    def duration_ms(self) -> int | None:
        known = [step.duration_ms for step in self.steps if step.duration_ms is not None]
        return sum(known) if known else None

    @property
    def has_snapshot(self) -> bool:
        return bool(
            self.snapshot_before
            and self.snapshot_after
            and self.snapshot_before.tree != self.snapshot_after.tree
        )

    @property
    def can_rollback(self) -> bool:
        return self.has_snapshot and bool(self.file_changes)

    @property
    def title(self) -> str:
        for step in self.steps:
            if step.kind in (StepKind.USER, StepKind.TEXT, StepKind.THINKING) and step.title:
                return step.title
        if self.steps:
            return self.steps[0].title
        return f"Turn {self.index}"

    def add_step(self, step: AgentStep) -> None:
        self.steps.append(step)
        if step.status is StepStatus.ERROR:
            self.status = StepStatus.ERROR
        elif step.status is StepStatus.RUNNING and self.status is not StepStatus.ERROR:
            self.status = StepStatus.RUNNING


@dataclass(frozen=True, slots=True)
class Capabilities:
    snapshots: bool = False
    rollback: bool = False
    usage: bool = True
    live: bool = True
    subagents: bool = False
    experimental: bool = False


@dataclass(slots=True)
class Session:
    id: str
    source: str
    title: str
    directory: Path | None
    created_at: datetime
    updated_at: datetime
    status: SessionStatus = SessionStatus.DONE
    project_id: str | None = None
    parent_id: str | None = None
    agent: str | None = None
    models: tuple[str, ...] = ()
    usage: Usage = field(default_factory=Usage)
    turn_count: int = 0
    capabilities: Capabilities = field(default_factory=Capabilities)
    archived: bool = False

    @property
    def project_name(self) -> str:
        if self.directory is None:
            return "unknown"
        return self.directory.name or str(self.directory)

    @property
    def is_child(self) -> bool:
        return bool(self.parent_id)


_TOOL_ALIASES: dict[str, ToolKind] = {
    "bash": ToolKind.BASH,
    "shell": ToolKind.BASH,
    "sh": ToolKind.BASH,
    "read": ToolKind.READ,
    "view": ToolKind.READ,
    "edit": ToolKind.EDIT,
    "multiedit": ToolKind.EDIT,
    "multi_edit": ToolKind.EDIT,
    "apply_patch": ToolKind.EDIT,
    "patch": ToolKind.EDIT,
    "write": ToolKind.WRITE,
    "create": ToolKind.WRITE,
    "grep": ToolKind.GREP,
    "glob": ToolKind.GREP,
    "search": ToolKind.GREP,
    "websearch": ToolKind.WEB,
    "web_search": ToolKind.WEB,
    "webfetch": ToolKind.WEB,
    "web_fetch": ToolKind.WEB,
    "task": ToolKind.TASK,
    "agent": ToolKind.TASK,
}


def canonical_tool(name: str | None) -> ToolKind:
    if not name:
        return ToolKind.OTHER
    return _TOOL_ALIASES.get(name.strip().lower(), ToolKind.OTHER)


def utc_now() -> datetime:
    return datetime.now(UTC)


def epoch_ms(value: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(value / 1000, tz=UTC)
        except (OverflowError, OSError, ValueError):
            pass
    return fallback or utc_now()


def iso_datetime(value: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except ValueError:
            pass
    return fallback or utc_now()


def truncate_output(value: Any, limit: int = MAX_OUTPUT_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        chunks: list[str] = []
        for item in value:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict):
                chunk = item.get("text") or item.get("content") or item.get("output")
                if chunk:
                    chunks.append(str(chunk))
        text = "\n".join(chunks)
    elif isinstance(value, dict):
        text = str(
            value.get("output")
            or value.get("content")
            or value.get("text")
            or value.get("stderr")
            or ""
        )
    else:
        text = str(value)
    if len(text) > limit:
        return text[:limit] + "\n… [truncated]"
    return text


def first_line(value: str | None, limit: int = 110) -> str:
    if not value:
        return ""
    line = next((item.strip() for item in value.splitlines() if item.strip()), "")
    return line[: limit - 1] + "…" if len(line) > limit else line


def humanize_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def humanize_age(timestamp: datetime, now: datetime | None = None) -> str:
    now = now or utc_now()
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    seconds = max(0, int((now - timestamp.astimezone(UTC)).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86_400}d"


def format_cost(value: float) -> str:
    if value <= 0:
        return "$0.00"
    if value < 0.01:
        return f"${value:.4f}"
    return f"${value:.2f}"
