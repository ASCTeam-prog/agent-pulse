"""Textual mission-control UI for agent-pulse."""

from __future__ import annotations

import contextlib
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, ListItem, ListView, SelectionList, Static, Tree

from .models import (
    AgentStep,
    FileChange,
    FileStatus,
    Session,
    SessionStatus,
    StepKind,
    StepStatus,
    ToolKind,
    Turn,
    first_line,
    format_cost,
    humanize_age,
    humanize_tokens,
)
from .rollback import RollbackFile, RollbackResult, RollbackService
from .sources import Source

_STATUS_STYLE = {
    SessionStatus.LIVE: "green",
    SessionStatus.IDLE: "yellow",
    SessionStatus.DONE: "bright_black",
    SessionStatus.ERROR: "red",
    SessionStatus.ARCHIVED: "bright_black",
}

_STATUS_GLYPH = {
    SessionStatus.LIVE: "●",
    SessionStatus.IDLE: "◐",
    SessionStatus.DONE: "○",
    SessionStatus.ERROR: "✖",
    SessionStatus.ARCHIVED: "▪",
}

_STEP_STYLE = {
    StepStatus.OK: "bright_black",
    StepStatus.RUNNING: "yellow",
    StepStatus.ERROR: "red",
    StepStatus.CANCELLED: "magenta",
}

_STEP_GLYPH = {
    StepStatus.OK: "✓",
    StepStatus.RUNNING: "◐",
    StepStatus.ERROR: "✖",
    StepStatus.CANCELLED: "×",
}

_KIND_STYLE = {
    StepKind.USER: "cyan",
    StepKind.THINKING: "magenta",
    StepKind.TEXT: "green",
    StepKind.TOOL: "blue",
    StepKind.PATCH: "yellow",
    StepKind.ERROR: "red",
    StepKind.COMPACTION: "yellow",
    StepKind.SYSTEM: "bright_black",
}

_TOOL_STYLE = {
    ToolKind.BASH: "yellow",
    ToolKind.READ: "cyan",
    ToolKind.EDIT: "magenta",
    ToolKind.WRITE: "green",
    ToolKind.GREP: "blue",
    ToolKind.WEB: "bright_blue",
    ToolKind.TASK: "yellow",
    ToolKind.OTHER: "bright_black",
}

_KIND_LABEL = {
    StepKind.USER: "USER",
    StepKind.THINKING: "THINK",
    StepKind.TEXT: "TEXT",
    StepKind.PATCH: "PATCH",
    StepKind.ERROR: "ERROR",
    StepKind.COMPACTION: "COMPACT",
    StepKind.SYSTEM: "SYS",
}


def _clip(value: str, limit: int) -> str:
    if limit <= 1:
        return value[:limit]
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _turn_title(turn: Turn) -> str:
    title = first_line(turn.title, 160)
    for prefix in ("User:", "Assistant:"):
        if title.startswith(prefix):
            title = title[len(prefix) :].strip()
    return title or f"Turn {turn.index}"


def _step_label(step: AgentStep) -> str:
    if step.kind is StepKind.TOOL and step.tool is not None:
        return step.tool.value.upper()
    return _KIND_LABEL.get(step.kind, step.kind.value.upper())


def _step_style(step: AgentStep) -> str:
    if step.kind is StepKind.TOOL and step.tool is not None:
        return _TOOL_STYLE.get(step.tool, "blue")
    return _KIND_STYLE.get(step.kind, "white")


def _duration(ms: int | None) -> str:
    if ms is None:
        return "—"
    if ms < 1_000:
        return f"{ms}ms"
    if ms < 60_000:
        return f"{ms / 1_000:.1f}s"
    minutes, seconds = divmod(ms // 1_000, 60)
    return f"{minutes}m{seconds:02d}s"


def _timestamp(value: datetime) -> str:
    local = value.astimezone()
    if local.year == datetime.now().year:
        return local.strftime("%b %d %H:%M:%S")
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _pretty_path(path: Path | str | None) -> str:
    if path is None:
        return "—"
    value = str(path)
    try:
        home = str(Path.home())
        if value.startswith(home):
            return "~" + value[len(home) :]
    except (OSError, ValueError):
        pass
    return value


def _usage(turn: Turn) -> str:
    total = turn.usage.total_tokens
    if total <= 0:
        return "—"
    return f"{humanize_tokens(total)} tok · {format_cost(turn.usage.cost)}"


def _session_card(session: Session) -> Text:
    style = _STATUS_STYLE[session.status]
    card = Text()
    card.append(f"{_STATUS_GLYPH[session.status]} ", style=f"bold {style}")
    card.append(session.status.value.upper(), style=f"bold {style}")
    card.append(f"  {humanize_age(session.updated_at)}", style="bright_black")
    card.append("\n")
    card.append(_clip(first_line(session.title, 120) or "Untitled session", 34), style="bold")
    card.append("\n")
    card.append(_clip(session.project_name, 16), style="cyan")
    card.append("  ", style="bright_black")
    card.append(humanize_tokens(session.usage.total_tokens), style="bright_black")
    card.append(" tok  ", style="bright_black")
    card.append(format_cost(session.usage.cost), style="green")
    return card


def _turn_label(turn: Turn) -> Text:
    style = _STEP_STYLE[turn.status]
    label = Text()
    label.append(f"{_STEP_GLYPH[turn.status]} ", style=f"bold {style}")
    label.append(f"T{turn.index:02d}", style="bold")
    label.append("  ")
    title_style = "bold" if turn.status is not StepStatus.RUNNING else ""
    label.append(_clip(_turn_title(turn), 42), style=title_style)
    label.append(f"  {len(turn.steps)} steps", style="bright_black")
    return label


def _step_node_label(step: AgentStep) -> Text:
    glyph = _STEP_GLYPH[step.status]
    status_style = _STEP_STYLE[step.status]
    kind_style = _step_style(step)
    label = Text()
    label.append(f"{glyph} ", style=f"bold {status_style}")
    label.append(f"{_step_label(step):<7}", style=f"bold {kind_style}")
    label.append(_clip(step.title, 52))
    if step.duration_ms is not None:
        label.append(f"  {_duration(step.duration_ms)}", style="bright_black")
    return label


def _hints(*pairs: tuple[str, str]) -> Text:
    text = Text()
    for index, (key, description) in enumerate(pairs):
        if index:
            text.append("  ", style="bright_black")
        text.append(f" {key} ", style="bold reverse")
        text.append(f" {description}", style="bright_black")
    return text


def _section(text: Text, title: str) -> None:
    text.append(title, style="bold cyan")
    text.append("\n")


def _kv(text: Text, key: str, value: str, style: str = "") -> None:
    text.append(f"{key:<11}", style="bright_black")
    text.append(value, style=style or None)
    text.append("\n")


def _rule(text: Text) -> None:
    text.append("─" * 30, style="bright_black")
    text.append("\n")


def _telemetry(
    session: Session | None,
    turn: Turn | None,
    step: AgentStep | None,
    changes: list[FileChange],
    snapshots: int,
    rollback_ready: bool,
    demo: bool,
) -> Text:
    if session is None:
        text = Text()
        _section(text, "NO ACTIVE SESSION")
        text.append(
            "Run an OpenCode session, or start the built-in demo with ",
            style="bright_black",
        )
        text.append("agent-pulse --demo", style="cyan")
        text.append(".\n")
        return text

    text = Text()
    status_style = _STATUS_STYLE[session.status]
    _section(text, "SOURCE")
    _kv(text, "source", session.source.upper())
    _kv(
        text,
        "status",
        f"{_STATUS_GLYPH[session.status]} {session.status.value.upper()}",
        f"bold {status_style}",
    )
    _kv(text, "updated", f"{humanize_age(session.updated_at)} ago")
    _kv(text, "path", _pretty_path(session.directory))
    _rule(text)

    _section(text, "SESSION")
    text.append(_clip(first_line(session.title, 140), 34), style="bold")
    text.append("\n")
    if session.models:
        _kv(text, "model", _clip(", ".join(session.models), 30))
    if session.agent:
        _kv(text, "agent", session.agent)
    _kv(text, "turns", str(session.turn_count))
    _kv(text, "tokens", humanize_tokens(session.usage.total_tokens))
    _kv(text, "cost", format_cost(session.usage.cost), "green")
    _kv(
        text,
        "snapshots",
        "demo" if demo else f"{snapshots} turns",
    )

    if turn is not None:
        _rule(text)
        _section(text, f"TURN {turn.index:02d}")
        turn_style = _STEP_STYLE[turn.status]
        _kv(
            text,
            "status",
            f"{_STEP_GLYPH[turn.status]} {turn.status.value.upper()}",
            f"bold {turn_style}",
        )
        _kv(text, "model", _clip(turn.model or "—", 30))
        _kv(text, "time", _timestamp(turn.timestamp))
        if turn.duration_ms is not None:
            _kv(text, "duration", _duration(turn.duration_ms))
        _kv(text, "tokens", _usage(turn))
        if rollback_ready:
            _kv(text, "rollback", "ready", "green")
        elif demo:
            _kv(text, "rollback", "demo only", "yellow")
        else:
            _kv(text, "rollback", "unavailable", "bright_black")

        if changes:
            text.append("\n")
            _section(text, "FILES")
            for change in changes[:5]:
                status_style = {
                    FileStatus.ADDED: "green",
                    FileStatus.MODIFIED: "yellow",
                    FileStatus.DELETED: "red",
                    FileStatus.RENAMED: "blue",
                    FileStatus.UNKNOWN: "bright_black",
                }[change.status]
                text.append(f"{change.status.value} ", style=f"bold {status_style}")
                text.append(_clip(change.display_path, 28))
                if change.additions is not None or change.deletions is not None:
                    text.append(
                        f"  +{change.additions or 0} -{change.deletions or 0}",
                        style="bright_black",
                    )
                text.append("\n")
            if len(changes) > 5:
                text.append(f"+{len(changes) - 5} more", style="bright_black")
                text.append("\n")

        if step is not None:
            _rule(text)
            _section(text, "SELECTED STEP")
            _kv(
                text,
                "kind",
                f"{_step_label(step)} · {step.status.value.upper()}",
                f"bold {_step_style(step)}",
            )
            text.append(_clip(step.title, 50), style="bold")
            text.append("\n")
            if step.duration_ms is not None:
                _kv(text, "duration", _duration(step.duration_ms))
            if step.error:
                _kv(text, "error", _clip(first_line(step.error, 80), 80), "red")
            elif step.output:
                _kv(text, "output", _clip(first_line(step.output, 80), 80), "bright_black")
            text.append("\n")
            text.append("enter for full detail", style="bright_black")

    return text


def _turn_detail(turn: Turn, changes: list[FileChange]) -> Text:
    text = Text()
    status_style = _STEP_STYLE[turn.status]
    text.append(f"TURN {turn.index:02d}", style="bold cyan")
    text.append("  ")
    text.append(
        f"{_STEP_GLYPH[turn.status]} {turn.status.value.upper()}",
        style=f"bold {status_style}",
    )
    text.append("\n")
    text.append(_turn_title(turn), style="bold")
    text.append("\n\n")

    _kv(text, "timestamp", _timestamp(turn.timestamp))
    _kv(text, "model", turn.model or "—")
    _kv(text, "duration", _duration(turn.duration_ms))
    _kv(text, "tokens", _usage(turn))
    if turn.snapshot_before and turn.snapshot_after:
        _kv(
            text,
            "snapshot",
            f"{turn.snapshot_before.tree[:10]} → {turn.snapshot_after.tree[:10]}",
        )
    else:
        _kv(text, "snapshot", "not available for this turn")

    if changes:
        text.append("\n")
        _section(text, "FILES")
        for change in changes:
            text.append(f" {change.status.value}  ", style="bold yellow")
            text.append(change.display_path)
            if change.additions is not None or change.deletions is not None:
                text.append(
                    f"  +{change.additions or 0} -{change.deletions or 0}",
                    style="bright_black",
                )
            text.append("\n")

    text.append("\n")
    _section(text, "STEPS")
    for index, step in enumerate(turn.steps, start=1):
        text.append(f" {index:02d}  ", style="bright_black")
        text.append(f"{_STEP_GLYPH[step.status]} ", style=f"bold {_STEP_STYLE[step.status]}")
        text.append(f"{_step_label(step):<7}", style=f"bold {_step_style(step)}")
        text.append(_clip(step.title, 80))
        if step.duration_ms is not None:
            text.append(f"  {_duration(step.duration_ms)}", style="bright_black")
        text.append("\n")
        if step.error:
            text.append(f"      {_clip(first_line(step.error, 100), 100)}\n", style="red")

    text.append("\n")
    text.append("Press enter on a step in the timeline for its full payload.", style="bright_black")
    return text


def _step_detail(step: AgentStep) -> Text:
    text = Text()
    text.append(_step_label(step), style=f"bold {_step_style(step)}")
    text.append("  ")
    text.append(step.status.value.upper(), style=f"bold {_STEP_STYLE[step.status]}")
    text.append("\n")
    text.append(step.title, style="bold")
    text.append("\n\n")

    _kv(text, "timestamp", _timestamp(step.timestamp))
    _kv(text, "model", step.model or "—")
    _kv(text, "duration", _duration(step.duration_ms))
    if step.tool_name_raw:
        _kv(text, "tool", step.tool_name_raw)
    if step.call_id:
        _kv(text, "call id", step.call_id)

    if step.input:
        text.append("\n")
        _section(text, "INPUT")
        payload = json.dumps(step.input, indent=2, ensure_ascii=False, default=str)
        text.append(_clip(payload, 40_000), style="bright_white")
        text.append("\n")

    if step.error:
        text.append("\n")
        _section(text, "ERROR")
        text.append(_clip(step.error, 40_000), style="red")
        text.append("\n")

    if step.output:
        text.append("\n")
        _section(text, "OUTPUT")
        text.append(_clip(step.output, 60_000))
        text.append("\n")

    if not step.input and not step.error and not step.output:
        text.append("\n")
        text.append("No input or output was recorded for this step.", style="bright_black")
    return text


def _diff_view(diff: str) -> Text:
    text = Text()
    if not diff.strip():
        text.append("No diff available.", style="bright_black")
        return text

    lines = diff.splitlines()
    truncated = False
    if len(lines) > 5_000:
        lines = lines[:5_000]
        truncated = True
    for line in lines:
        if line.startswith("+++") or line.startswith("---"):
            style = "bold bright_white"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        elif line.startswith("@@"):
            style = "bold cyan"
        elif line.startswith("diff --git"):
            style = "bold"
        else:
            style = ""
        text.append(line + "\n", style=style)
    if truncated:
        text.append("\n… diff truncated at 5,000 lines\n", style="bold yellow")
    return text


class SessionList(ListView, inherit_bindings=False):
    """ListView with Enter left to the app (detail, not duplicate select)."""

    BINDINGS = [binding for binding in ListView.BINDINGS if binding.key != "enter"]


class TimelineTree(Tree, inherit_bindings=False):
    """Tree with Enter left to the app."""

    BINDINGS = [binding for binding in Tree.BINDINGS if binding.key != "enter"]


class BodyScreen(ModalScreen):
    """Read-only modal used for both turn/step details and diffs."""

    BINDINGS = [
        Binding("escape", "close", "close", show=False),
        Binding("q", "close", "close", show=False),
    ]

    def __init__(
        self,
        title: str,
        body: Text,
        *,
        dialog_id: str,
        subtitle: str | None = None,
        hint_description: str = "close",
    ) -> None:
        super().__init__()
        self.modal_title = title
        self.body = body
        self.dialog_id = dialog_id
        self.subtitle = subtitle
        self.hint_description = hint_description

    def compose(self) -> ComposeResult:
        with Vertical(id=self.dialog_id, classes="modal-dialog"):
            yield Static(Text(self.modal_title, style="bold cyan"), classes="modal-title")
            if self.subtitle:
                yield Static(Text(self.subtitle, style="bright_black"), classes="modal-subtitle")
            with VerticalScroll(classes="modal-scroll", id=f"{self.dialog_id}-scroll"):
                yield Static(self.body, classes="modal-body", id=f"{self.dialog_id}-body")
            yield Static(
                _hints(("esc/q", self.hint_description)),
                classes="modal-hints",
            )

    def action_close(self) -> None:
        self.dismiss(None)


class RollbackScreen(ModalScreen):
    """File-level Safe Rollback confirmation."""

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("q", "cancel", "cancel", show=False),
        Binding("a", "apply", "apply", show=False),
    ]

    def __init__(
        self,
        *,
        session: Session,
        turn: Turn,
        service: RollbackService | None,
        changes: list[FileChange],
        plan: list[RollbackFile],
        unavailable_reason: str | None = None,
    ) -> None:
        super().__init__()
        self.session = session
        self.turn = turn
        self.service = service
        self.changes = changes
        self.plan = plan
        self.unavailable_reason = unavailable_reason
        self.plan_by_path = {item.change.path: item for item in plan}
        ordered = [self.plan_by_path.get(change.path) for change in changes]
        self.items = [item for item in ordered if item is not None]
        self.safe_items = [
            item for item in self.items if item.safe and item.action in ("restore", "delete")
        ]
        self.blocked_items = [item for item in self.items if item not in self.safe_items]

    def compose(self) -> ComposeResult:
        with Vertical(id="rollback-dialog", classes="modal-dialog"):
            yield Static(Text("SAFE ROLLBACK", style="bold cyan"), classes="modal-title")
            yield Static(
                Text(
                    f"Turn {self.turn.index:02d} · {_turn_title(self.turn)}",
                    style="bold",
                ),
                classes="modal-subtitle",
            )
            if self.unavailable_reason is not None or self.service is None:
                reason = self.unavailable_reason or "Rollback is unavailable for this turn."
                yield Static(
                    Text(reason, style="yellow"),
                    id="rollback-reason",
                )
                yield Static(
                    Text(
                        "Nothing on disk will be touched. Press esc to close.",
                        style="bright_black",
                    ),
                    classes="modal-hints",
                )
                yield Button("Close", id="rollback-cancel", variant="default")
                return

            yield Static(
                Text(
                    "Restores the snapshot taken before this turn. "
                    "A backup is written first; files that drifted are never touched.",
                    style="bright_black",
                ),
                id="rollback-summary",
            )

            if self.safe_items:
                selections = [
                    (self._selection_label(item), item.change.path, True)
                    for item in self.safe_items
                ]
                yield SelectionList(*selections, id="rollback-files")
            else:
                yield Static(
                    Text(
                        "Every changed file has drifted since this turn. Rollback is blocked.",
                        style="yellow",
                    ),
                    id="rollback-reason",
                )

            if self.blocked_items:
                blocked = Text()
                blocked.append("BLOCKED\n", style="bold red")
                for item in self.blocked_items[:8]:
                    blocked.append(f"✖ {item.change.display_path}\n", style="red")
                    if item.reason:
                        blocked.append(f"  {item.reason}\n", style="bright_black")
                if len(self.blocked_items) > 8:
                    blocked.append(
                        f"+{len(self.blocked_items) - 8} more blocked\n",
                        style="bright_black",
                    )
                yield Static(blocked, id="rollback-blocked")

            yield Static("", id="rollback-error")
            with Horizontal(id="rollback-buttons"):
                if self.safe_items:
                    yield Button(
                        "Rollback selected",
                        id="rollback-apply",
                        variant="warning",
                        disabled=not self.safe_items,
                    )
                yield Button("Cancel", id="rollback-cancel", variant="default")
            yield Static(
                _hints(("space", "toggle"), ("a", "apply"), ("esc", "cancel")),
                classes="modal-hints",
            )

    def _selection_label(self, item: RollbackFile) -> Text:
        change = item.change
        label = Text()
        label.append(f"{change.status.value} ", style="bold yellow")
        label.append(change.display_path)
        if change.additions is not None or change.deletions is not None:
            label.append(
                f"  +{change.additions or 0} -{change.deletions or 0}",
                style="bright_black",
            )
        if item.action == "delete":
            label.append("  (delete)", style="bright_black")
        return label

    def on_selection_list_selected_changed(
        self, event: SelectionList.SelectedChanged
    ) -> None:
        try:
            button = self.query_one("#rollback-apply", Button)
        except Exception:
            return
        button.disabled = not event.selection_list.selected

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "rollback-cancel":
            self.action_cancel()
        elif event.button.id == "rollback-apply":
            self.action_apply()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_apply(self) -> None:
        if self.service is None:
            self.dismiss(None)
            return
        try:
            selection = self.query_one("#rollback-files", SelectionList)
        except Exception:
            return
        selected = [str(path) for path in selection.selected]
        if not selected:
            return
        try:
            result = self.service.apply(self.session, self.turn, selected)
        except Exception as exc:  # pragma: no cover - defensive UI boundary
            self._show_error(f"Rollback failed: {exc}")
            return
        if not result.applied:
            self._show_error("\n".join(result.messages) or "No files were changed.")
            return
        self.dismiss(result)

    def _show_error(self, message: str) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#rollback-error", Static).update(Text(message, style="red"))


class PulseApp(App):
    """Three-pane TUI: sessions, turn timeline, telemetry."""

    CSS_PATH = "app.tcss"
    TITLE = "agent-pulse"

    BINDINGS = [
        Binding("j", "next_session", "next session", show=False),
        Binding("k", "previous_session", "previous session", show=False),
        Binding("h", "previous_turn", "previous turn", show=False),
        Binding("l", "next_turn", "next turn", show=False),
        Binding("enter", "details", "details", show=False),
        Binding("d", "diff", "diff", show=False),
        Binding("r", "rollback", "rollback", show=False),
        Binding("q", "quit", "quit", show=False),
    ]

    def __init__(
        self,
        source: Source | None,
        *,
        demo: bool = False,
        rollback: RollbackService | None = None,
        notice: str | None = None,
        empty_title: str | None = None,
        empty_detail: str | None = None,
        refresh_interval: float = 2.0,
        source_label: str = "opencode",
    ) -> None:
        super().__init__()
        self.source = source
        self.demo = demo
        self.rollback = rollback
        self.notice = notice
        self.empty_title = empty_title or "No sessions found"
        self.empty_detail = empty_detail or (
            "Run an OpenCode session, then start agent-pulse again.\n\n"
            "Explore the UI with: agent-pulse --demo"
        )
        self.refresh_interval = max(0.1, refresh_interval)
        self.source_label = source_label
        self.sessions: list[Session] = []
        self.current_session: Session | None = None
        self.turns: list[Turn] = []
        self._session_cards: dict[str, Static] = {}
        self._card_order: list[str] = []
        self._turn_nodes: dict[str, Any] = {}
        self._step_nodes: dict[str, Any] = {}
        self._expanded_turns: set[str] = set()
        self._collapsed_turns: set[str] = set()
        self._selected_turn_id: str | None = None
        self._selected_step_id: str | None = None
        self.follow_latest = True
        self._fingerprint: tuple[Any, ...] | None = None
        self._changes_cache: dict[tuple[str, str], list[FileChange]] = {}
        self._updating = False
        self._rebuilding_tree = False
        self._syncing_cards = False
        self._syncing_index = False
        self._suppress_until = 0.0
        self._empty_shown = False
        self._last_error_at = 0.0

    # --------------------------------------------------------------- lifecycle
    def compose(self) -> ComposeResult:
        yield Horizontal(
            Static(Text("◆ AGENT PULSE", style="bold bright_cyan"), id="brand"),
            Static(Text("", style="bright_black"), id="crumb"),
            Static("", id="mode"),
            id="topbar",
        )
        yield Static("", id="notice", classes="hidden")
        with Horizontal(id="body"):
            with Vertical(id="sessions-pane", classes="pane"):
                yield SessionList(id="sessions-list")
                yield Static("", id="sessions-empty", classes="hidden")
            with Vertical(id="timeline-pane", classes="pane"):
                yield Static("", id="timeline-summary")
                yield TimelineTree("turns", id="timeline")
                yield Static("", id="timeline-empty", classes="hidden")
            with Vertical(id="telemetry-pane", classes="pane"), VerticalScroll(
                id="telemetry-scroll"
            ):
                yield Static("", id="telemetry-body")
        yield Static(
            _hints(
                ("j/k", "sessions"),
                ("h/l", "turns"),
                ("enter", "detail"),
                ("d", "diff"),
                ("r", "rollback"),
                ("tab", "focus"),
                ("q", "quit"),
            ),
            id="hints",
        )

    async def on_mount(self) -> None:
        self._timeline = self.query_one("#timeline", TimelineTree)
        self._timeline.show_root = False
        self._timeline.show_guides = True
        self._sessions_list = self.query_one("#sessions-list", SessionList)
        self._sessions_empty = self.query_one("#sessions-empty", Static)
        self._timeline_empty = self.query_one("#timeline-empty", Static)
        self._timeline_summary = self.query_one("#timeline-summary", Static)
        self._telemetry_body = self.query_one("#telemetry-body", Static)
        self._sessions_pane = self.query_one("#sessions-pane", Vertical)
        self._timeline_pane = self.query_one("#timeline-pane", Vertical)
        self._telemetry_pane = self.query_one("#telemetry-pane", Vertical)
        self._crumb = self.query_one("#crumb", Static)
        self._mode = self.query_one("#mode", Static)
        self._notice = self.query_one("#notice", Static)

        self._sessions_pane.border_title = "SESSIONS"
        self._timeline_pane.border_title = "TIMELINE"
        self._telemetry_pane.border_title = "TELEMETRY"

        if self.notice:
            self._notice.update(Text(self.notice, style="bold"))
            self._notice.remove_class("hidden")
        self._set_mode("DEMO" if self.demo else self.source_label.upper(), self.demo)

        if self.source is None:
            self._show_empty(force=True)
            return
        if not self.demo:
            with contextlib.suppress(Exception):
                self._sessions_list.focus()
        await self._refresh_sessions()
        self.set_interval(self.refresh_interval, self._refresh_sessions)

    # ------------------------------------------------------------------ refresh
    async def _refresh_sessions(self) -> None:
        if self._updating or self.source is None:
            return
        if self._is_modal():
            return
        self._updating = True
        try:
            try:
                sessions = self.source.sessions(limit=100)
            except Exception as exc:
                self._notify_error(f"Could not read sessions: {exc}")
                return
            if not sessions:
                self._show_empty()
                return

            self._show_content()
            previous_id = self.current_session.id if self.current_session else None
            rebuilt = await self._sync_cards(sessions)
            self.sessions = sessions
            index = next(
                (i for i, session in enumerate(sessions) if session.id == previous_id),
                0,
            )
            if previous_id is None or rebuilt:
                self._syncing_index = True
                try:
                    self._sessions_list.index = index
                finally:
                    self._syncing_index = False
            current = sessions[index]
            session_changed = previous_id != current.id
            self.current_session = current
            if session_changed:
                self._reset_selection()
            self._reload_turns(force=session_changed or rebuilt)
            self._update_chrome()
            self._update_telemetry()
        finally:
            self._updating = False

    async def _sync_cards(self, sessions: list[Session]) -> bool:
        ids = [session.id for session in sessions]
        if ids != self._card_order:
            self._syncing_cards = True
            try:
                await self._sessions_list.clear()
                self._session_cards = {}
                items: list[ListItem] = []
                for session in sessions:
                    card = Static(_session_card(session), classes="session-card")
                    self._session_cards[session.id] = card
                    items.append(ListItem(card))
                if items:
                    await self._sessions_list.mount_all(items)
                self._card_order = ids
            finally:
                self._syncing_cards = False
            return True
        for session in sessions:
            card = self._session_cards.get(session.id)
            if card is not None:
                card.update(_session_card(session))
        return False

    def _reset_selection(self) -> None:
        self._expanded_turns.clear()
        self._collapsed_turns.clear()
        self._selected_turn_id = None
        self._selected_step_id = None
        self.follow_latest = True
        self._fingerprint = None

    def _reload_turns(self, *, force: bool = False) -> None:
        if self.current_session is None or self.source is None:
            return
        try:
            turns = self.source.turns(self.current_session)
        except Exception as exc:
            self.turns = []
            self._notify_error(f"Could not read turns: {exc}")
            self._show_timeline_empty("Timeline unavailable while the database is busy.")
            return
        previous_latest = self.turns[-1].id if self.turns else None
        self.turns = turns
        latest = turns[-1].id if turns else None
        turn_ids = {turn.id for turn in turns}
        if self.follow_latest and latest is not None and latest != previous_latest:
            self._selected_turn_id = latest
            self._selected_step_id = None
        if self._selected_turn_id not in turn_ids:
            self._selected_turn_id = latest
            self._selected_step_id = None
            self.follow_latest = True
        fingerprint = self._make_fingerprint(turns)
        if force or fingerprint != self._fingerprint:
            self._fingerprint = fingerprint
            self._rebuild_timeline()
        if not turns:
            self._show_timeline_empty(
                "This session has no messages yet. The agent may be waiting for input."
            )
        else:
            self._show_content()

    @staticmethod
    def _make_fingerprint(turns: list[Turn]) -> tuple[Any, ...]:
        return tuple(
            (
                turn.id,
                turn.status.value,
                turn.usage.total_tokens,
                tuple(
                    (
                        step.id,
                        step.status.value,
                        len(step.output or ""),
                        step.duration_ms,
                        bool(step.error),
                    )
                    for step in turn.steps
                ),
            )
            for turn in turns
        )

    # -------------------------------------------------------------------- tree
    def _rebuild_timeline(self) -> None:
        self._rebuilding_tree = True
        self._suppress_until = time.monotonic() + 0.25
        self._timeline = self.query_one("#timeline", TimelineTree)
        try:
            self._timeline.clear()
            self._timeline.root.expand()
            self._turn_nodes = {}
            self._step_nodes = {}
            selected_turn = self.current_turn
            for index, turn in enumerate(self.turns):
                auto_open = (
                    turn.id == (selected_turn.id if selected_turn else "")
                    or index >= len(self.turns) - 2
                )
                expanded = (turn.id in self._expanded_turns or auto_open) and (
                    turn.id not in self._collapsed_turns
                )
                turn_node = self._timeline.root.add(
                    _turn_label(turn),
                    data=turn,
                    expand=expanded,
                )
                self._turn_nodes[turn.id] = turn_node
                for step in turn.steps:
                    step_node = turn_node.add(
                        _step_node_label(step),
                        data=step,
                        expand=False,
                        allow_expand=False,
                    )
                    self._step_nodes[step.id] = step_node

            target = None
            if self._selected_step_id:
                target = self._step_nodes.get(self._selected_step_id)
            if target is None and self._selected_turn_id:
                target = self._turn_nodes.get(self._selected_turn_id)
            if target is None and self.turns:
                target = self._turn_nodes.get(self.turns[-1].id)
            if target is not None:
                self._timeline.move_cursor(target)
        finally:
            self._rebuilding_tree = False
        target_turn = self._selected_turn_id
        target_step = self._selected_step_id
        self.call_after_refresh(
            lambda: self._restore_timeline_cursor(target_turn, target_step)
        )
        self._show_content()
        self._update_chrome()

    def _restore_timeline_cursor(self, turn_id: str | None, step_id: str | None) -> None:
        target = None
        if step_id:
            target = self._step_nodes.get(step_id)
        if target is None and turn_id:
            target = self._turn_nodes.get(turn_id)
        if target is None and self.turns:
            target = self._turn_nodes.get(self.turns[-1].id)
        if target is not None and self._timeline.cursor_node is not target:
            self._timeline.move_cursor(target)

    def _show_content(self) -> None:
        self._empty_shown = False
        self._sessions_list.remove_class("hidden")
        self._sessions_empty.add_class("hidden")
        self._timeline.remove_class("hidden")
        self._timeline_empty.add_class("hidden")
        self._timeline_summary.remove_class("hidden")

    def _show_timeline_empty(self, message: str) -> None:
        self._timeline.add_class("hidden")
        self._timeline_empty.update(Text(message, style="bright_black"))
        self._timeline_empty.remove_class("hidden")
        self._timeline_summary.update(Text(""))
        self._timeline_pane.border_title = "TIMELINE"
        self._update_telemetry()

    def _show_empty(self, *, force: bool = False) -> None:
        if self._empty_shown and not force:
            return
        self._empty_shown = True
        self.sessions = []
        self.current_session = None
        self.turns = []
        self._card_order = []
        self._session_cards = {}
        self._fingerprint = None
        self._sessions_list.add_class("hidden")
        self._sessions_empty.update(
            Text(
                "No sessions.\n\nStart an OpenCode session, then let agent-pulse refresh.",
                style="bright_black",
            )
        )
        self._sessions_empty.remove_class("hidden")
        self._timeline.add_class("hidden")
        empty = Text()
        empty.append(self.empty_title + "\n\n", style="bold")
        empty.append(self.empty_detail, style="bright_black")
        self._timeline_empty.update(empty)
        self._timeline_empty.remove_class("hidden")
        self._timeline_summary.add_class("hidden")
        self._sessions_pane.border_title = "SESSIONS · 0"
        self._timeline_pane.border_title = "TIMELINE"
        self._telemetry_pane.border_title = "TELEMETRY"
        self._crumb.update(Text(f"{self.source_label} / no sessions", style="bright_black"))
        self._set_mode("EMPTY", False)
        self._telemetry_body.update(
            _telemetry(None, None, None, [], 0, False, self.demo)
        )

    def _update_chrome(self) -> None:
        session = self.current_session
        if session is None:
            return
        source = "demo" if self.demo else session.source
        self._crumb.update(
            Text(f"{source} / {_clip(first_line(session.title, 100), 70)}", style="bright_black")
        )
        self._set_mode("DEMO" if self.demo else self.source_label.upper(), self.demo)
        self._sessions_pane.border_title = f"SESSIONS · {len(self.sessions)}"
        if self.turns:
            turn = self.current_turn
            if turn:
                position = f"T{turn.index:02d}/{len(self.turns)}"
            else:
                position = f"{len(self.turns)} turns"
            self._timeline_pane.border_title = f"TIMELINE · {position}"
            steps = sum(len(turn.steps) for turn in self.turns)
            cost = sum(turn.usage.cost for turn in self.turns)
            summary = Text()
            summary.append(f"{len(self.turns)} turns · {steps} steps · ", style="bright_black")
            summary.append(format_cost(cost), style="green")
            if any(
                step.status is StepStatus.RUNNING
                for turn in self.turns
                for step in turn.steps
            ):
                summary.append("  ·  ", style="bright_black")
                summary.append("running", style="yellow")
            self._timeline_summary.update(summary)
            self._timeline_summary.remove_class("hidden")
        self._update_telemetry()

    def _set_mode(self, label: str, demo: bool) -> None:
        if not hasattr(self, "_mode"):
            return
        self._mode.update(Text(label, style="bold"))
        self._mode.remove_class("mode-demo", "mode-live", "mode-empty")
        if not self.sessions and self.current_session is None:
            self._mode.add_class("mode-empty")
        elif demo:
            self._mode.add_class("mode-demo")
        else:
            self._mode.add_class("mode-live")

    # ---------------------------------------------------------------- actions
    def _is_modal(self) -> bool:
        try:
            return isinstance(self.screen, ModalScreen)
        except ScreenStackError:
            # A queued timer or node event can arrive while Textual unwinds
            # the screen stack during shutdown.  Treat that as busy.
            return True

    def action_next_session(self) -> None:
        self._move_session(1)

    def action_previous_session(self) -> None:
        self._move_session(-1)

    def _move_session(self, delta: int) -> None:
        if self._is_modal() or not self.sessions:
            return
        current = self._sessions_list.index
        index = 0 if current is None else current
        target = max(0, min(len(self.sessions) - 1, index + delta))
        if target == index:
            return
        self._syncing_index = True
        try:
            self._sessions_list.index = target
        finally:
            self._syncing_index = False
        self._activate_session(target)

    def _activate_session(self, index: int) -> None:
        if not (0 <= index < len(self.sessions)):
            return
        session = self.sessions[index]
        changed = self.current_session is None or self.current_session.id != session.id
        self.current_session = session
        if changed:
            self._reset_selection()
        self._reload_turns(force=changed)
        self._update_chrome()
        self._update_telemetry()

    def action_previous_turn(self) -> None:
        self._move_turn(-1)

    def action_next_turn(self) -> None:
        self._move_turn(1)

    def _move_turn(self, delta: int) -> None:
        if self._is_modal() or not self.turns:
            return
        current = self.current_turn
        index = current.index - 1 if current else len(self.turns) - 1
        target = max(0, min(len(self.turns) - 1, index + delta))
        turn = self.turns[target]
        self._selected_turn_id = turn.id
        self._selected_step_id = None
        self.follow_latest = target == len(self.turns) - 1
        self._expanded_turns.add(turn.id)
        node = self._turn_nodes.get(turn.id)
        if node is not None:
            node.expand()
            self._timeline.move_cursor(node)
        self._update_chrome()
        self._update_telemetry()

    @property
    def current_turn(self) -> Turn | None:
        if not self.turns:
            return None
        if self._selected_turn_id:
            for turn in self.turns:
                if turn.id == self._selected_turn_id:
                    return turn
        return self.turns[-1]

    @property
    def current_step(self) -> AgentStep | None:
        turn = self.current_turn
        if turn is None or not self._selected_step_id:
            return None
        for step in turn.steps:
            if step.id == self._selected_step_id:
                return step
        return None

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if self._is_modal() or self._updating or self._syncing_cards:
            return
        if event.list_view is not self._sessions_list or not self.sessions:
            return
        index = event.list_view.index
        if index is None or not (0 <= index < len(self.sessions)):
            return
        session = self.sessions[index]
        if self.current_session is not None and session.id == self.current_session.id:
            return
        self._activate_session(index)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if self._updating or self._rebuilding_tree or self._is_modal():
            return
        if not self._timeline.has_focus:
            return
        if time.monotonic() < self._suppress_until:
            return
        self._sync_selection_from_node(event.node)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        if self._updating or self._rebuilding_tree:
            return
        self._sync_selection_from_node(event.node)

    def _sync_selection_from_node(self, node: Any) -> None:
        data = node.data
        if isinstance(data, Turn):
            self._selected_turn_id = data.id
            self._selected_step_id = None
            self.follow_latest = data.id == self.turns[-1].id if self.turns else False
        elif isinstance(data, AgentStep):
            self._selected_turn_id = data.turn_id
            self._selected_step_id = data.id
            self.follow_latest = bool(self.turns) and data.turn_id == self.turns[-1].id
        else:
            return
        self._update_chrome()
        self._update_telemetry()

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        if self._updating or self._rebuilding_tree:
            return
        data = event.node.data
        if isinstance(data, Turn):
            self._expanded_turns.add(data.id)
            self._collapsed_turns.discard(data.id)

    def on_tree_node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        if self._updating or self._rebuilding_tree:
            return
        data = event.node.data
        if isinstance(data, Turn):
            self._collapsed_turns.add(data.id)
            self._expanded_turns.discard(data.id)

    def _update_telemetry(self) -> None:
        if not hasattr(self, "_telemetry_body"):
            return
        session = self.current_session
        turn = self.current_turn
        step = self.current_step
        changes = self._turn_changes(turn) if turn is not None else []
        snapshots = sum(1 for item in self.turns if item.has_snapshot)
        ready = bool(
            self.rollback
            and self.rollback.available
            and turn is not None
            and turn.has_snapshot
        )
        self._telemetry_body.update(
            _telemetry(
                session,
                turn,
                step,
                changes,
                snapshots,
                ready,
                self.demo,
            )
        )

    def _turn_changes(self, turn: Turn | None) -> list[FileChange]:
        if turn is None or self.current_session is None:
            return []
        key = (self.current_session.id, turn.id)
        cached = self._changes_cache.get(key)
        if cached is not None:
            return cached
        if turn.file_changes:
            changes = list(turn.file_changes)
            self._changes_cache[key] = changes
            return changes
        if self.rollback is not None and turn.has_snapshot:
            try:
                changes = self.rollback.changes_for_turn(self.current_session, turn)
            except Exception:
                changes = []
            self._changes_cache[key] = changes
            return changes
        return []

    def action_details(self) -> None:
        if self._is_modal():
            return
        turn = self.current_turn
        if turn is None:
            self.notify("No turn selected.", severity="warning")
            return
        step = self.current_step
        if step is not None:
            self.push_screen(
                BodyScreen(
                    f"STEP · {_step_label(step)}",
                    _step_detail(step),
                    dialog_id="step-dialog",
                )
            )
        else:
            self.push_screen(
                BodyScreen(
                    f"TURN {turn.index:02d}",
                    _turn_detail(turn, self._turn_changes(turn)),
                    dialog_id="detail-dialog",
                )
            )

    def action_diff(self) -> None:
        if self._is_modal():
            return
        turn = self.current_turn
        if turn is None or self.current_session is None:
            self.notify("No turn selected.", severity="warning")
            return
        diff = ""
        if self.rollback is not None and turn.has_snapshot:
            try:
                diff = self.rollback.diff_text(self.current_session, turn)
            except Exception as exc:
                self.notify(f"Could not read diff: {exc}", severity="error")
                return
        else:
            chunks = [change.diff for change in turn.file_changes if change.diff]
            diff = "\n".join(chunks)
        if not diff.strip() or diff.strip() == "No diff available for this turn.":
            self.notify("No file changes recorded for this turn.", severity="warning")
            return
        self.push_screen(
            BodyScreen(
                f"DIFF · TURN {turn.index:02d}",
                _diff_view(diff),
                dialog_id="diff-dialog",
                hint_description="close",
            )
        )

    def action_rollback(self) -> None:
        if self._is_modal():
            return
        turn = self.current_turn
        session = self.current_session
        if turn is None or session is None:
            self.notify("No turn selected.", severity="warning")
            return
        if self.demo:
            self.push_screen(
                RollbackScreen(
                    session=session,
                    turn=turn,
                    service=None,
                    changes=[],
                    plan=[],
                    unavailable_reason=(
                        "Demo mode replays synthetic sessions and never touches disk. "
                        "Rollback is available for OpenCode turns with snapshots."
                    ),
                )
            )
            return
        if self.rollback is None:
            self.push_screen(
                RollbackScreen(
                    session=session,
                    turn=turn,
                    service=None,
                    changes=[],
                    plan=[],
                    unavailable_reason=(
                        "No OpenCode snapshot store was found for this session, "
                        "so there is nothing to restore safely."
                    ),
                )
            )
            return
        if not self.rollback.available:
            self.push_screen(
                RollbackScreen(
                    session=session,
                    turn=turn,
                    service=None,
                    changes=[],
                    plan=[],
                    unavailable_reason=(
                        "The snapshot store is present but git is not available. "
                        "Safe Rollback needs git to read snapshot trees."
                    ),
                )
            )
            return
        if not turn.has_snapshot:
            self.push_screen(
                RollbackScreen(
                    session=session,
                    turn=turn,
                    service=None,
                    changes=[],
                    plan=[],
                    unavailable_reason=(
                        "This turn has no snapshot pair, so rollback is unavailable."
                    ),
                )
            )
            return

        try:
            changes = self.rollback.changes_for_turn(session, turn)
        except Exception as exc:
            self.notify(f"Could not inspect snapshot changes: {exc}", severity="error")
            return
        if not changes:
            self.push_screen(
                RollbackScreen(
                    session=session,
                    turn=turn,
                    service=None,
                    changes=[],
                    plan=[],
                    unavailable_reason="This turn recorded no file changes.",
                )
            )
            return
        try:
            plan = self.rollback.plan(session, turn, [change.path for change in changes])
        except Exception as exc:
            self.notify(f"Could not build rollback plan: {exc}", severity="error")
            return
        planned = {item.change.path for item in plan}
        for change in changes:
            if change.path not in planned:
                plan.append(
                    RollbackFile(
                        change=change,
                        reason="Path is outside the project worktree; not eligible.",
                    )
                )
        self.push_screen(
            RollbackScreen(
                session=session,
                turn=turn,
                service=self.rollback,
                changes=changes,
                plan=plan,
            ),
            callback=self._rollback_finished,
        )

    def _rollback_finished(self, result: object) -> None:
        if not isinstance(result, RollbackResult):
            return
        if result.applied:
            destination = f"\nBackup: {result.backup_dir}" if result.backup_dir else ""
            self.notify(
                f"Restored {len(result.applied)} file(s).{destination}",
                title="Safe Rollback complete",
                severity="information",
                timeout=12,
            )
        else:
            self.notify(
                "\n".join(result.messages) or "No files were changed.",
                title="Safe Rollback",
                severity="warning",
                timeout=10,
            )
        if result.skipped:
            self.notify(
                f"{len(result.skipped)} file(s) were skipped. "
                "Re-open rollback to inspect drift details.",
                title="Some files were skipped",
                severity="warning",
                timeout=10,
            )

    def _notify_error(self, message: str) -> None:
        now = time.monotonic()
        if now - self._last_error_at < 8:
            return
        self._last_error_at = now
        self.notify(message, severity="warning", timeout=8)
