"""Command-line entry point for agent-pulse."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from . import __version__
from .app import PulseApp
from .rollback import RollbackService
from .sources import DemoSource, OpenCodeSQLiteSource, discover_opencode


class SourceChoice(StrEnum):
    AUTO = "auto"
    OPENCODE = "opencode"
    DEMO = "demo"


def _empty_detail() -> str:
    return (
        "OpenCode is installed but has no local sessions yet.\n\n"
        "Run an OpenCode session, then start agent-pulse again.\n\n"
        "Explore the UI now with:  agent-pulse --demo"
    )


def _no_database_detail() -> str:
    return (
        "No OpenCode database was found in the standard data directories.\n\n"
        "Start a session with OpenCode, then run agent-pulse again.\n\n"
        "Explore the UI now with:  agent-pulse --demo"
    )


def _run(
    demo: Annotated[
        bool,
        typer.Option(
            "--demo",
            is_flag=True,
            help="Use the built-in simulated sessions (no local data is read or written).",
        ),
    ] = False,
    source: Annotated[
        SourceChoice,
        typer.Option(
            "--source",
            help="Where to read sessions from. auto falls back to the demo when empty.",
        ),
    ] = SourceChoice.AUTO,
    db: Annotated[
        Path | None,
        typer.Option(
            "--db",
            exists=True,
            file_okay=True,
            dir_okay=False,
            readable=True,
            help="Read an explicit OpenCode SQLite database instead of auto-discovery.",
        ),
    ] = None,
    speed: Annotated[
        float,
        typer.Option(
            "--speed",
            min=0.1,
            help="Demo playback speed multiplier (for example 2.0).",
        ),
    ] = 1.0,
    refresh: Annotated[
        float,
        typer.Option(
            "--refresh",
            min=0.5,
            help="Live refresh interval in seconds.",
        ),
    ] = 2.0,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            is_flag=True,
            help="Show the version and exit.",
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Mission control and a safe time machine for local AI agent sessions."""
    if version:
        typer.echo(f"agent-pulse {__version__}")
        raise typer.Exit()

    label = "opencode"
    notice: str | None = None
    empty_title = "No local OpenCode sessions"
    empty_detail = _empty_detail()
    selected = source
    if demo:
        selected = SourceChoice.DEMO

    actual_source: OpenCodeSQLiteSource | DemoSource | None = None
    if selected is SourceChoice.DEMO:
        actual_source = DemoSource(speed=speed)
        label = "demo"
        notice = "Demo mode · simulated sessions · nothing on disk is touched."
    elif db is not None:
        database = db.expanduser().resolve()
        snapshot_root = database.parent / "snapshot"
        actual_source = OpenCodeSQLiteSource(
            database,
            snapshot_root=snapshot_root if snapshot_root.is_dir() else None,
        )
    elif selected is SourceChoice.OPENCODE:
        actual_source = discover_opencode()
        if actual_source is None:
            empty_title = "No local OpenCode database"
            empty_detail = _no_database_detail()
    else:
        candidate = discover_opencode()
        available = False
        error: str | None = None
        if candidate is not None:
            try:
                available = bool(candidate.sessions(limit=1))
            except Exception as exc:
                error = type(exc).__name__
        if candidate is not None and available:
            actual_source = candidate
        else:
            actual_source = DemoSource(speed=speed)
            label = "demo"
            if error:
                notice = (
                    f"Could not read the local OpenCode database ({error}) "
                    "— showing the built-in demo."
                )
            elif candidate is not None:
                notice = "No local OpenCode sessions found — showing the built-in demo."
            else:
                notice = "No local OpenCode installation found — showing the built-in demo."

    rollback: RollbackService | None = None
    snapshot_root = getattr(actual_source, "snapshot_root", None)
    if snapshot_root is not None and Path(snapshot_root).is_dir():
        try:
            rollback = RollbackService(Path(snapshot_root))
        except Exception:
            rollback = None

    app = PulseApp(
        actual_source,
        demo=actual_source is not None and isinstance(actual_source, DemoSource),
        rollback=rollback,
        notice=notice,
        empty_title=empty_title,
        empty_detail=empty_detail,
        refresh_interval=0.25 if isinstance(actual_source, DemoSource) else refresh,
        source_label=label,
    )
    app.run()


def main() -> None:
    """Console-script entry point."""
    typer.run(_run)


if __name__ == "__main__":
    main()
