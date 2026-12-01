"""The `doctor` command: scan, ask, repair, re-scan, and report for people or programs."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.prompt import Prompt

from rookery.cli_helpers import RUN
from rookery.doctor import (
    Action,
    ActionKind,
    ActionStatus,
    ApplyContext,
    Finding,
    Scan,
    Severity,
    apply,
    scan,
    shown_paths,
)
from rookery.program import Program
from rookery.registry import get_program


SCHEMA_VERSION = 1
_MARKS = {Severity.ERROR: "[red]✗[/]", Severity.WARNING: "[yellow]⚠[/]", Severity.INFO: "[blue]ℹ[/]"}
_CHOICE_KEYS = {ActionKind.REINSTALL: "r", ActionKind.ADOPT_BASELINE: "a"}
# Findings whose paths stay out of terminal output, which the detail already summarizes
_QUIET_PATHS = frozenset({"doctor-backups"})


def run_doctor(names: list[str], fix: bool, deep: bool, json_output: bool, allow_foreign_root: bool) -> int:
    """
    Run the doctor command end to end.

    Parameters
    ----------
    names : list[str]
        Programs to check; empty checks every program and the install root.
    fix : bool
        Apply every automatic action without prompting.
    deep : bool
        Hash every recorded file.
    json_output : bool
        Print one JSON document on stdout, with progress on stderr; never prompts.
    allow_foreign_root : bool
        Continue without prompting when the bin directory links into another root.

    Returns
    -------
    int
        Exit status: 0 when nothing at warning or error severity remains and no action
        failed, 1 otherwise.
    """
    out = Console()
    progress = Console(stderr=True) if json_output else out
    try:
        selected: list[Program] | None = [get_program(name) for name in names] if len(names) > 0 else None
    except KeyError as error:
        progress.print(f"[red]Error: {escape(str(error))}[/]")
        return 1

    interactive = not fix and not json_output and sys.stdin.isatty()
    initial = scan(selected, deep)
    if not json_output:
        _render_scan(out, initial)

    approved: set[str] = set()
    if fix:
        approved = {action.id for action in initial.all_actions if action.automatic}
    elif interactive:
        approved = _ask(out, initial)

    final: Scan | None = None
    # --fix always applies, since applying also refreshes the stat cache of matching files
    if fix or len(approved) > 0:
        context = ApplyContext(
            console=progress, interactive=interactive, allow_foreign_root=allow_foreign_root, deep=deep
        )
        asyncio.run(apply(initial, approved, context))
        final = scan(selected, deep)
        if not json_output:
            _render_outcomes(out, initial)

    latest = final if final is not None else initial
    failed = any(action.status in (ActionStatus.FAILED, ActionStatus.BLOCKED) for action in initial.all_actions)
    healthy = len(latest.problems) == 0 and not failed

    if json_output:
        print(json.dumps(_payload(names, fix, deep, initial, final, healthy), indent=2))
    else:
        _render_summary(out, initial, final, healthy, interactive or fix)
    return 0 if healthy else 1


def _render_scan(console: Console, result: Scan) -> None:
    """
    Print the environment checks and every finding, grouped by program.

    Parameters
    ----------
    console : Console
        Where to print.
    result : Scan
        Scan to show.
    """
    console.print("[bold]Environment[/]")
    for _, check in result.environment:
        mark = "[green]✓[/]" if check.ok else "[yellow]⚠[/]"
        console.print(f"  {mark} {escape(check.label)}: {escape(check.summary)}")
        if not check.ok:
            for detail in check.details:
                if isinstance(detail, str):
                    console.print(f"      [dim]{escape(detail)}[/]")
    console.print()

    baselines = _baseline_group(result)
    grouped = {id(finding) for finding in baselines}
    groups: dict[str | None, list[Finding]] = {}
    for finding in result.all_findings:
        if finding.code.startswith("env-") or id(finding) in grouped:
            continue
        groups.setdefault(finding.program, []).append(finding)

    actions = {action.id: action for action in result.all_actions}
    for name in sorted(groups, key=lambda key: "" if key is None else key):
        heading = "Install root" if name is None else _program_heading(name)
        console.print(f"[bold cyan]{escape(heading)}[/]")
        for finding in groups[name]:
            console.print(f"  {_MARKS[finding.severity]} {escape(finding.detail)}")
            paths = shown_paths(finding)
            if paths != "" and finding.code not in _QUIET_PATHS:
                console.print(f"      [dim]{escape(paths)}[/]")
            for line in _fix_lines(finding, actions):
                console.print(f"      {line}")
        console.print()

    if len(baselines) > 0:
        names = ", ".join(finding.program or "" for finding in baselines)
        console.print("[bold cyan]Integrity baselines[/]")
        console.print(
            f"  {_MARKS[Severity.INFO]} {len(baselines)} programs have no integrity baseline: {escape(names)}"
        )
        console.print("      [dim]Installed before rookery recorded one; installs from now on record it.[/]")
        console.print("      [green]fix (needs your OK):[/] reinstall them for verified baselines")
        console.print("      [green]fix (needs your OK):[/] record their current files as baselines")
        console.print()


def _baseline_group(result: Scan) -> list[Finding]:
    """
    Collect the missing-baseline findings offered as one question rather than one each.

    Parameters
    ----------
    result : Scan
        Scan to look through.

    Returns
    -------
    list[Finding]
        The `manifest-missing` findings still offering both alternatives, when there
        are at least two; otherwise empty.
    """
    findings = [finding for finding in result.all_findings if finding.code == "manifest-missing"]
    findings = [finding for finding in findings if len(finding.action_ids) > 1]
    return findings if len(findings) > 1 else []


def _program_heading(name: str) -> str:
    """
    Name a program with its installed version for a group heading.

    Parameters
    ----------
    name : str
        Program name.

    Returns
    -------
    str
        "name version", or the bare name when no version is recorded.
    """
    try:
        program = get_program(name)
    except KeyError:
        return name
    return f"{name} {program.read_version_file()}" if program.version_file.exists() else name


def _fix_lines(finding: Finding, actions: dict[str, Action]) -> list[str]:
    """
    Describe how a finding gets fixed, one line per action or the manual command.

    Parameters
    ----------
    finding : Finding
        Finding to describe.
    actions : dict[str, Action]
        Planned actions by id.

    Returns
    -------
    list[str]
        Rich-markup lines.
    """
    lines = []
    for action_id in finding.action_ids:
        action = actions[action_id]
        label = "fix" if action.automatic else "fix (needs your OK)"
        lines.append(f"[green]{label}:[/] {escape(action.summary)}")
    if finding.manual is not None:
        lines.append(f"[yellow]manual:[/] {escape(finding.manual)}")
    return lines


def _ask(console: Console, result: Scan) -> set[str]:
    """
    Ask which actions to apply: all automatic ones at once, then each decision.

    Parameters
    ----------
    console : Console
        Where to print.
    result : Scan
        Scan whose actions to offer.

    Returns
    -------
    set[str]
        Ids of the approved actions.
    """
    approved: set[str] = set()
    actions = result.all_actions
    automatic = [action for action in actions if action.automatic]
    if len(automatic) > 0:
        listed = "; ".join(action.summary for action in automatic)
        noun = "fix" if len(automatic) == 1 else "fixes"
        if typer.confirm(f"Apply {len(automatic)} {noun} ({listed})?", default=True):
            approved.update(action.id for action in automatic)

    decided: set[str] = set()
    by_id = {action.id: action for action in actions}
    baselines = _baseline_group(result)
    if len(baselines) > 0:
        answer = Prompt.ask(
            f"{len(baselines)} programs have no integrity baseline: reinstall them for verified baselines (r), "
            "record their current files as baselines (a), or skip (s)?",
            console=console,
            choices=["r", "a", "s"],
            default="s",
            show_choices=False,
        )
        wanted = {"r": ActionKind.REINSTALL, "a": ActionKind.ADOPT_BASELINE}.get(answer)
        for finding in baselines:
            decided.update(finding.action_ids)
            approved.update(action_id for action_id in finding.action_ids if by_id[action_id].kind is wanted)
    for finding in result.all_findings:
        choices = [by_id[action_id] for action_id in finding.action_ids if not by_id[action_id].automatic]
        choices = [action for action in choices if action.id not in decided]
        if len(choices) == 0:
            continue
        decided.update(action.id for action in choices)
        if len(choices) == 1:
            if typer.confirm(f"{choices[0].summary[0].upper()}{choices[0].summary[1:]}?", default=False):
                approved.add(choices[0].id)
            continue
        keys = {_CHOICE_KEYS.get(action.kind, str(index)): action for index, action in enumerate(choices, 1)}
        options = ", ".join(f"{action.summary} ({key})" for key, action in keys.items())
        answer = Prompt.ask(
            escape(f"{finding.detail}: {options}, or skip (s)?"),
            console=console,
            choices=[*keys, "s"],
            default="s",
            show_choices=False,
        )
        if answer in keys:
            approved.add(keys[answer].id)
    if len(approved) > 0:
        console.print()
    return approved


def _render_outcomes(console: Console, result: Scan) -> None:
    """
    Print what each approved action did.

    Parameters
    ----------
    console : Console
        Where to print.
    result : Scan
        Scan whose actions ran.
    """
    for action in result.all_actions:
        if action.status is ActionStatus.APPLIED:
            line = f"  [green]✓[/] {escape(action.summary)}"
            if action.error is not None:
                line += f" [yellow]({escape(action.error)})[/]"
            console.print(line)
        elif action.status in (ActionStatus.FAILED, ActionStatus.BLOCKED):
            console.print(f"  [red]✗[/] {escape(action.summary)}: {escape(action.error or action.status)}")
        else:
            continue
        if action.backup is not None:
            console.print(f"      [dim]previous files saved to {escape(action.backup)}[/]")
    console.print()


def _render_summary(console: Console, initial: Scan, final: Scan | None, healthy: bool, offered: bool) -> None:
    """
    Print the closing line, and what remains after repairs.

    Parameters
    ----------
    console : Console
        Where to print.
    initial : Scan
        The first scan.
    final : Scan | None
        The scan after repairs, None when nothing was applied.
    healthy : bool
        Whether the run ends healthy.
    offered : bool
        Whether the user was offered the fixes (a prompt or --fix).
    """
    latest = final if final is not None else initial
    if healthy:
        infos = [finding for finding in latest.all_findings if finding.severity is Severity.INFO]
        suffix = f" ({len(infos)} informational notes above)" if len(infos) > 0 and final is None else ""
        console.print(f"[green]✓ No problems found{suffix}[/]")
        return
    remaining = latest.problems
    if final is not None:
        for finding in remaining:
            program = f"{finding.program}: " if finding.program is not None else ""
            console.print(f"  {_MARKS[finding.severity]} {escape(program + finding.detail)}")
            if finding.manual is not None:
                console.print(f"      [yellow]manual:[/] {escape(finding.manual)}")
    noun = "problem remains" if len(remaining) == 1 else "problems remain"
    console.print(f"[yellow]{len(remaining)} {noun}.[/]")
    fixable = any(action.status is ActionStatus.PLANNED for action in initial.all_actions)
    if not offered and fixable:
        console.print(f"[dim]Run `{RUN} doctor --fix` to apply the automatic fixes, or run it in a terminal.[/]")


def _payload(
    names: list[str], fix: bool, deep: bool, initial: Scan, final: Scan | None, healthy: bool
) -> dict[str, Any]:
    """
    Build the JSON document `doctor --json` prints.

    Parameters
    ----------
    names : list[str]
        Programs requested, empty for all.
    fix : bool
        Whether --fix was given.
    deep : bool
        Whether every file was hashed.
    initial : Scan
        The first scan, whose actions carry their outcomes.
    final : Scan | None
        The scan after repairs, None when nothing was applied.
    healthy : bool
        Whether the run ends healthy.

    Returns
    -------
    dict[str, Any]
        JSON-ready payload.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "scope": list(names) if len(names) > 0 else None,
        "apply_requested": fix,
        "verification": "content" if deep else "metadata",
        "environment": [
            {
                "code": code,
                "label": check.label,
                "ok": check.ok,
                "summary": check.summary,
                "details": [detail for detail in check.details if isinstance(detail, str)],
                "data": check.data,
            }
            for code, check in initial.environment
        ],
        "actions": [action.to_dict() for action in initial.all_actions],
        "initial": _scan_payload(initial),
        "final": None if final is None else _scan_payload(final),
        "healthy": healthy,
    }


def _scan_payload(result: Scan) -> dict[str, Any]:
    """
    Serialize one scan's findings.

    Parameters
    ----------
    result : Scan
        Scan to serialize.

    Returns
    -------
    dict[str, Any]
        Findings and the number of files hashed.
    """
    return {
        "findings": [finding.to_dict() for finding in result.all_findings],
        "files_hashed": result.hashed,
    }
