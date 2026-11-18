"""Find and repair problems with what rookery has installed.

A scan is read-only: it reads state and manifests itself, takes no program locks (taking
one runs interrupted-install recovery), and never constructs `SystemLinker`, whose
constructor creates directories. It produces findings, each pointing at the actions that
would fix it. Applying an action takes the program's lock, re-scans the program, and
works from the fresh scan, so a repair acts on what is on disk at that moment.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import secrets
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import (
    dataclass,
    field,
    replace,
)
from datetime import (
    UTC,
    datetime,
)
from enum import StrEnum
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from rookery.cli_helpers import RUN
from rookery.config import config
from rookery.deb_program import DebProgram
from rookery.file_io import (
    discard_path,
    is_temp_name,
)
from rookery.health_checks import (
    HEALTH_CHECKS,
    CheckResult,
)
from rookery.manifest import (
    MANIFEST_FILENAME,
    Manifest,
    build_manifest,
    racy_cutoff,
    read_manifest,
    verify_manifest,
    write_manifest,
)
from rookery.operations import (
    noninteractive_installs,
    reinstall_system_packages,
)
from rookery.privilege import (
    preflight,
    require_writable_integration,
)
from rookery.program import Program
from rookery.registry import list_programs
from rookery.state import (
    LEGACY_SOURCE,
    STATE_FILENAME,
    InstalledState,
    LinkRecord,
    PinState,
    ProgramState,
    program_state_lock_async,
    write_program_state_atomic,
)
from rookery.sudo import SudoManager
from rookery.system import (
    SystemLinker,
    _render_desktop_entry,
)
from rookery.version_sources import VersionResolution
from rookery.workflows.install import install_or_update_program
from rookery.workflows.update import _pinned_resolution


# Stable finding codes for the `info` health checks, keyed by check function name
_ENV_CODES = {
    "check_architecture": "env-architecture",
    "check_install_root": "env-install-root",
    "check_bin_dir_on_path": "env-path",
    "check_shadowed_commands": "env-shadowed",
    "check_foreign_roots": "env-foreign-roots",
}
# Paths listed in a human-readable finding before the rest are summarized
_SHOWN_PATHS = 3


class Severity(StrEnum):
    """How much a finding matters; info findings leave the exit status at 0."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class ActionKind(StrEnum):
    """What a repair does."""

    RECOVER = "recover"
    REPAIR_STATE = "repair-state"
    REINSTALL = "reinstall"
    RELINK = "relink"
    ADOPT_BASELINE = "adopt-baseline"
    REMOVE_LINK = "remove-link"


class ActionStatus(StrEnum):
    """Where an action stands after a run."""

    PLANNED = "planned"
    APPLIED = "applied"
    SKIPPED = "skipped"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass
class Action:
    """
    One repair, covering every finding of its kind for one program.

    Attributes
    ----------
    id : str
        Stable identifier, "<program>:<kind>" or "<kind>:<path>" for root-level actions.
    kind : ActionKind
        What the action does.
    program : str | None
        Program the action repairs, None for root-level actions.
    automatic : bool
        True when `--fix` applies it; False when it needs a decision.
    summary : str
        One line saying what the action will do.
    paths : list[str]
        Link paths a RELINK writes, or the link a REMOVE_LINK removes.
    status : ActionStatus
        Outcome, PLANNED until a run applies, skips, or fails it.
    error : str | None
        Why the action failed or was blocked.
    backup : str | None
        Directory holding what the action replaced.
    """

    id: str
    kind: ActionKind
    program: str | None
    automatic: bool
    summary: str
    paths: list[str] = field(default_factory=list)
    status: ActionStatus = ActionStatus.PLANNED
    error: str | None = None
    backup: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict."""
        return {
            "id": self.id,
            "kind": str(self.kind),
            "program": self.program,
            "automatic": self.automatic,
            "summary": self.summary,
            "paths": list(self.paths),
            "status": str(self.status),
            "error": self.error,
            "backup": self.backup,
        }


@dataclass(frozen=True)
class Finding:
    """
    One problem doctor found.

    Attributes
    ----------
    code : str
        Stable kebab-case identifier, the machine contract.
    severity : Severity
        How much it matters.
    program : str | None
        Program it concerns, None for environment and root-level findings.
    detail : str
        One sentence describing the problem.
    paths : tuple[str, ...]
        Paths involved, relative to the install dir for payload files.
    action_ids : tuple[str, ...]
        Actions that fix it; several mean alternatives to choose between.
    manual : str | None
        Shell command for the user to run when no action applies.
    """

    code: str
    severity: Severity
    program: str | None
    detail: str
    paths: tuple[str, ...] = ()
    action_ids: tuple[str, ...] = ()
    manual: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict."""
        return {
            "code": self.code,
            "severity": str(self.severity),
            "program": self.program,
            "detail": self.detail,
            "paths": list(self.paths),
            "action_ids": list(self.action_ids),
            "manual": self.manual,
        }


@dataclass(frozen=True)
class ExpectedLink:
    """
    A link a program's install should have, and what it should point at.

    Attributes
    ----------
    path : Path
        Link path in the bin or man directory.
    target : Path
        File inside the install dir the link points at.
    section : str | None
        Man section key for a man page link, None for a command link.
    """

    path: Path
    target: Path
    section: str | None


@dataclass
class ProgramScan:
    """
    Findings and planned actions for one program, with what applying them needs.

    Attributes
    ----------
    program : Program
        Program scanned.
    findings : list[Finding]
        Problems found.
    actions : dict[ActionKind, Action]
        Planned actions by kind.
    hashed : int
        Files whose contents were read.
    repaired_state : ProgramState | None
        State a REPAIR_STATE action writes.
    links : dict[str, ExpectedLink]
        Expected links by path, for a RELINK action.
    desktop_entry : dict[str, str] | None
        Desktop entry fields for a RELINK action that rewrites it.
    """

    program: Program
    findings: list[Finding] = field(default_factory=list)
    actions: dict[ActionKind, Action] = field(default_factory=dict)
    hashed: int = 0
    repaired_state: ProgramState | None = None
    links: dict[str, ExpectedLink] = field(default_factory=dict)
    desktop_entry: dict[str, str] | None = None

    def add(
        self,
        code: str,
        severity: Severity,
        detail: str,
        paths: list[str] | tuple[str, ...] = (),
        actions: tuple[Action, ...] = (),
        manual: str | None = None,
    ) -> None:
        """
        Record a finding, merging its actions into the program's plan.

        Parameters
        ----------
        code : str
            Finding code.
        severity : Severity
            Finding severity.
        detail : str
            One-sentence description.
        paths : list[str] | tuple[str, ...]
            Paths involved.
        actions : tuple[Action, ...]
            Actions that fix it. An action of a kind already planned merges into the
            planned one: paths are added, and it becomes automatic when either is.
        manual : str | None
            Shell command for the user when no action applies.
        """
        ids = []
        for action in actions:
            planned = self.actions.get(action.kind)
            if planned is None:
                self.actions[action.kind] = action
                planned = action
            else:
                if action.automatic and not planned.automatic:
                    planned.automatic = True
                    planned.summary = action.summary
                planned.paths.extend(path for path in action.paths if path not in planned.paths)
            ids.append(planned.id)
        self.findings.append(Finding(code, severity, self.program.name, detail, tuple(paths), tuple(ids), manual))


@dataclass
class Scan:
    """
    The result of one doctor scan.

    Attributes
    ----------
    environment : list[tuple[str, CheckResult]]
        Health check results with their stable codes.
    programs : list[ProgramScan]
        Per-program results for every installed program in scope, in name order.
    findings : list[Finding]
        Root-level and environment findings.
    actions : list[Action]
        Root-level actions.
    """

    environment: list[tuple[str, CheckResult]] = field(default_factory=list)
    programs: list[ProgramScan] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)

    @property
    def all_findings(self) -> list[Finding]:
        """Every finding, environment and root first."""
        return self.findings + [finding for scan in self.programs for finding in scan.findings]

    @property
    def all_actions(self) -> list[Action]:
        """Every planned action, per-program first in run order, then root-level."""
        ordered = [scan.actions[kind] for scan in self.programs for kind in ActionKind if kind in scan.actions]
        return ordered + self.actions

    @property
    def hashed(self) -> int:
        """Files whose contents the scan read."""
        return sum(scan.hashed for scan in self.programs)

    @property
    def problems(self) -> list[Finding]:
        """Findings at warning or error severity."""
        return [finding for finding in self.all_findings if finding.severity is not Severity.INFO]


# --------------------------------------------------------------------------------------
# Scanning
# --------------------------------------------------------------------------------------


def scan(selected: list[Program] | None, deep: bool) -> Scan:
    """
    Scan the environment, the install root, and installed programs.

    Parameters
    ----------
    selected : list[Program] | None
        Programs to scan, None for every registered program plus root-level checks.
    deep : bool
        True hashes every recorded file.

    Returns
    -------
    Scan
        Findings and planned actions.
    """
    result = Scan()
    for check in HEALTH_CHECKS:
        code = _ENV_CODES.get(check.__name__, f"env-{check.__name__.removeprefix('check_')}")
        check_result = check()
        result.environment.append((code, check_result))
        if not check_result.ok:
            detail = f"{check_result.label}: {check_result.summary}"
            result.findings.append(Finding(code, Severity.WARNING, None, detail))

    programs = sorted(selected if selected is not None else list_programs(), key=lambda prog: prog.name)
    for program in programs:
        program_scan = scan_program(program, deep)
        if len(program_scan.findings) > 0 or program.install_dir.exists():
            result.programs.append(program_scan)
    _scan_root(result, programs, whole_root=selected is None)
    return result


def scan_program(program: Program, deep: bool) -> ProgramScan:
    """
    Scan one program, keeping any unexpected error inside its own result.

    Parameters
    ----------
    program : Program
        Program to scan.
    deep : bool
        True hashes every recorded file.

    Returns
    -------
    ProgramScan
        Findings and planned actions; empty when the program is not installed.
    """
    result = ProgramScan(program)
    try:
        _scan_program(result, deep)
    except Exception as error:  # noqa: BLE001 - one program's failure must not end the scan
        result.findings.clear()
        result.actions.clear()
        result.add("scan-error", Severity.WARNING, f"Could not scan {program.name}: {error}")
    _absorb_into_reinstall(result)
    return result


def _absorb_into_reinstall(result: ProgramScan) -> None:
    """
    Fold a program's relink and baseline actions into an automatic reinstall, which covers both.

    A reinstall writes a fresh manifest and then repairs the links it leaves broken, so
    the findings those actions answered point at the reinstall instead.

    Parameters
    ----------
    result : ProgramScan
        Scan whose plan to simplify.
    """
    reinstall = result.actions.get(ActionKind.REINSTALL)
    # A reinstall awaiting a decision is one alternative among others, which stay offered
    if reinstall is None or not reinstall.automatic:
        return
    absorbed = set()
    for kind in (ActionKind.RELINK, ActionKind.ADOPT_BASELINE):
        action = result.actions.pop(kind, None)
        if action is not None:
            absorbed.add(action.id)
    if len(absorbed) == 0:
        return
    for index, finding in enumerate(result.findings):
        if any(action_id in absorbed for action_id in finding.action_ids):
            ids = [reinstall.id if action_id in absorbed else action_id for action_id in finding.action_ids]
            result.findings[index] = replace(finding, action_ids=tuple(dict.fromkeys(ids)))


def _scan_program(result: ProgramScan, deep: bool) -> None:
    """
    Fill a program's scan result; see `scan_program`.

    Parameters
    ----------
    result : ProgramScan
        Result to fill.
    deep : bool
        True hashes every recorded file.
    """
    program = result.program
    install_dir = program.install_dir
    if not install_dir.exists() and not install_dir.is_symlink():
        return
    if not install_dir.is_dir() or install_dir.is_symlink():
        result.add(
            "scan-error",
            Severity.WARNING,
            f"{install_dir} is not a directory",
            manual=f"inspect {shlex.quote(str(install_dir))}, then remove it",
        )
        return
    if _parked_install(program) is not None and not program.version_file.exists():
        # The root scan plans the recovery; the tree here is mid-swap
        return

    state = _scan_state(result)
    if not program.version_file.exists():
        if state is not None and state.installed is not None:
            installed = state.installed
            result.add(
                "version-missing",
                Severity.ERROR,
                "The install never completed (.version is missing)",
                actions=(_reinstall_action(program, installed.version, automatic=True),),
            )
        else:
            result.add(
                "version-missing",
                Severity.ERROR,
                "The install never completed and records no version",
                actions=(_reinstall_action(program, None, automatic=False),),
            )
        return

    version = program.read_version_file()
    if state is not None and state.installed is not None and state.installed.version != version:
        result.add(
            "version-mismatch",
            Severity.WARNING,
            f".version says {version} while the state file records {state.installed.version}",
            actions=(_reinstall_action(program, state.installed.version, automatic=False),),
        )
        # Which version the files should match is the open question; settle it first
        return

    if isinstance(program, DebProgram):
        _scan_deb(result, state, version)
        return

    _scan_payload(result, deep)
    _scan_links(result, state)


def _scan_state(result: ProgramScan) -> ProgramState | None:
    """
    Read a program's state file, planning a repair when it does not validate.

    Parameters
    ----------
    result : ProgramScan
        Result to add findings to.

    Returns
    -------
    ProgramState | None
        The state as rookery would use it: parsed, salvaged, or rebuilt. None when the
        program has neither a state file nor `.version`.
    """
    program = result.program
    path = program.install_dir / STATE_FILENAME
    if not path.exists():
        return program.read_state() if program.version_file.exists() else None

    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        data = None
        reason = f"cannot be parsed ({error})"
    else:
        try:
            return ProgramState.from_dict(data)
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            reason = f"fails validation ({error!r})"

    salvaged = _salvage_state(program, data)
    automatic = salvaged is not None
    repaired = salvaged if salvaged is not None else _rebuilt_state(program)
    result.repaired_state = repaired
    pin_note = "the pin is kept" if automatic else "its pin cannot be recovered and is cleared"
    action = Action(
        id=f"{program.name}:{ActionKind.REPAIR_STATE}",
        kind=ActionKind.REPAIR_STATE,
        program=program.name,
        automatic=automatic,
        summary=f"repair the {program.name} state file ({pin_note})",
    )
    result.add(
        "state-invalid" if automatic else "state-unreadable",
        Severity.ERROR,
        f"The state file {reason}",
        paths=(str(path),),
        actions=(action,),
    )
    return repaired


def _salvage_state(program: Program, data: Any) -> ProgramState | None:
    """
    Rebuild a state from the fields of a parsed but invalid state file that validate.

    Parameters
    ----------
    program : Program
        Program the state belongs to.
    data : Any
        Parsed JSON, or None when the file did not parse.

    Returns
    -------
    ProgramState | None
        The salvaged state, or None when the pin cannot be validated, since dropping an
        intact pin silently would let `update` move the program.
    """
    if not isinstance(data, dict):
        return None
    raw_pin = data.get("pin")
    pin: PinState | None = None
    if raw_pin is not None:
        try:
            pin = PinState.from_dict(raw_pin)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
    installed: InstalledState | None = None
    raw_installed = data.get("installed")
    try:
        installed = InstalledState.from_dict(raw_installed) if isinstance(raw_installed, dict) else None
    except (KeyError, TypeError, ValueError, AttributeError):
        installed = None
    if installed is None:
        installed = _rebuilt_state(program).installed
    links: list[LinkRecord] = []
    raw_links = data.get("links")
    if isinstance(raw_links, list):
        for raw in raw_links:
            try:
                record = LinkRecord.from_dict(raw)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if _holds_link(Path(record.path), record.target):
                links.append(record)
    return ProgramState(program=program.name, installed=installed, pin=pin, links=links)


def _rebuilt_state(program: Program) -> ProgramState:
    """
    Build a state from `.version`, the manifest, and the links found on disk.

    Parameters
    ----------
    program : Program
        Program the state belongs to.

    Returns
    -------
    ProgramState
        A state with no pin, the installed identity the manifest or `.version` gives,
        and records for the expected links that point at their targets.
    """
    installed = None
    if program.version_file.exists():
        version = program.read_version_file()
        upstream_id = version
        try:
            manifest = read_manifest(program.install_dir)
        except (OSError, ValueError):
            manifest = None
        if manifest is not None and manifest.version == version:
            upstream_id = manifest.upstream_id
        installed = InstalledState(
            version=version, requested=version, source=LEGACY_SOURCE, upstream_id=upstream_id, installed_at=""
        )
    links = [
        LinkRecord(str(link.path), str(link.target))
        for link in _expected_links(program, None)
        if _holds_link(link.path, str(link.target))
    ]
    return ProgramState(program=program.name, installed=installed, links=links)


def _scan_deb(result: ProgramScan, state: ProgramState | None, version: str) -> None:
    """
    Check a system package through dpkg.

    Parameters
    ----------
    result : ProgramScan
        Result to add findings to.
    state : ProgramState | None
        The program's state.
    version : str
        Version `.version` records.
    """
    program = result.program
    assert isinstance(program, DebProgram)
    package = program.deb_package_name
    if shutil.which("dpkg-query") is None:
        return
    query = subprocess.run(
        ["dpkg-query", "-W", "-f", "${Status}\t${Version}", package], capture_output=True, text=True, check=False
    )
    status, _, installed_version = query.stdout.partition("\t")
    if query.returncode != 0 or not status.endswith(" installed"):
        result.add(
            "deb-missing",
            Severity.ERROR,
            f"The {package} package rookery installed is no longer installed",
            actions=(_reinstall_action(program, version, automatic=True),),
        )
        return
    recorded = state.installed.version if state is not None and state.installed is not None else version
    moved = installed_version != recorded
    if moved:
        result.add(
            "deb-version-moved",
            Severity.INFO,
            f"apt has {package} at {installed_version}; rookery installed {recorded}",
        )
    verify = subprocess.run(["dpkg", "--verify", package], capture_output=True, text=True, check=False)
    damaged = [line.split()[-1] for line in verify.stdout.splitlines() if " c /" not in line and line.strip() != ""]
    if len(damaged) == 0:
        return
    if moved:
        result.add(
            "deb-damaged",
            Severity.ERROR,
            f"{len(damaged)} files of the {package} package are missing or changed",
            paths=damaged,
            manual=f"sudo apt install --reinstall {shlex.quote(package)}",
        )
        return
    result.add(
        "deb-damaged",
        Severity.ERROR,
        f"{len(damaged)} files of the {package} package are missing or changed",
        paths=damaged,
        actions=(_reinstall_action(program, recorded, automatic=True),),
    )


def _scan_payload(result: ProgramScan, deep: bool) -> None:
    """
    Compare a program's files with its manifest.

    Parameters
    ----------
    result : ProgramScan
        Result to add findings to.
    deep : bool
        True hashes every recorded file.
    """
    program = result.program
    version = program.read_version_file()
    try:
        manifest = read_manifest(program.install_dir)
    except ValueError as error:
        result.add(
            "manifest-invalid",
            Severity.WARNING,
            f"The file manifest {error}",
            paths=(MANIFEST_FILENAME,),
            actions=(_reinstall_action(program, version, automatic=True),),
        )
        return
    except OSError as error:
        result.add("scan-error", Severity.WARNING, f"Cannot read the file manifest: {error.strerror}")
        return

    if manifest is None:
        result.add(
            "manifest-missing",
            Severity.INFO,
            "No integrity baseline (installed before rookery recorded one)",
            actions=(
                _reinstall_action(program, version, automatic=False, why="for a verified baseline"),
                Action(
                    id=f"{program.name}:{ActionKind.ADOPT_BASELINE}",
                    kind=ActionKind.ADOPT_BASELINE,
                    program=program.name,
                    automatic=False,
                    summary=f"record the current {program.name} files as its baseline",
                ),
            ),
        )
        return

    verification = verify_manifest(program.install_dir, manifest, deep)
    result.hashed += verification.hashed
    if len(verification.missing) > 0:
        result.add(
            "file-missing",
            Severity.ERROR,
            f"{_count(verification.missing, 'file')} missing",
            paths=verification.missing,
            actions=(_reinstall_action(program, version, automatic=True),),
        )
    if len(verification.modified) > 0:
        result.add(
            "file-modified",
            Severity.ERROR,
            f"{_count(verification.modified, 'file')} modified",
            paths=verification.modified,
            actions=(_reinstall_action(program, version, automatic=True),),
        )
    if len(verification.changing) > 0:
        result.add(
            "changed-during-scan",
            Severity.WARNING,
            f"{_count(verification.changing, 'file')} kept changing while being read",
            paths=verification.changing,
        )
    if len(verification.unreadable) > 0:
        result.add(
            "scan-error",
            Severity.WARNING,
            f"{_count(verification.unreadable, 'path')} could not be read",
            paths=verification.unreadable,
        )
    if len(verification.extra) > 0:
        result.add(
            "file-extra",
            Severity.INFO,
            f"{_count(verification.extra, 'file')} present that the install did not write",
            paths=verification.extra,
        )


def _scan_links(result: ProgramScan, state: ProgramState | None) -> None:
    """
    Check a program's command links, man page links, and desktop entry.

    Parameters
    ----------
    result : ProgramScan
        Result to add findings to.
    state : ProgramState | None
        The program's state, whose link records tell an unlinked program from one
        whose links were deleted.
    """
    program = result.program
    expected = _expected_links(program, state)
    result.links = {str(link.path): link for link in expected}

    absent_targets = [
        str(link.target.relative_to(program.install_dir)) for link in expected if not link.target.exists()
    ]
    if len(absent_targets) > 0 and not any(finding.code == "file-missing" for finding in result.findings):
        result.add(
            "file-missing",
            Severity.ERROR,
            f"{_count(absent_targets, 'file')} missing",
            paths=absent_targets,
            actions=(_reinstall_action(program, program.read_version_file(), automatic=True),),
        )

    missing: list[str] = []
    stale: list[str] = []
    conflicts: list[str] = []
    present = 0
    for link in expected:
        match _classify_link(link, program.install_dir):
            case "ok":
                present += 1
            case "missing":
                missing.append(str(link.path))
            case "stale":
                stale.append(str(link.path))
            case "conflict":
                conflicts.append(str(link.path))

    entry: dict[str, str] | None = None
    try:
        entry = program.get_desktop_entry()
    except FileNotFoundError:
        entry = None
    result.desktop_entry = entry
    desktop_path = config.desktop_dir / f"{program.name}.desktop"
    desktop_state = "none"
    if entry is not None:
        if not desktop_path.exists():
            desktop_state = "missing"
        elif not _desktop_is_current(desktop_path, entry):
            desktop_state = "stale"
        else:
            present += 1

    recorded = state is not None and len(state.links) > 0
    if present == 0 and len(stale) == 0 and len(conflicts) == 0 and not recorded:
        if len(missing) > 0 or desktop_state == "missing":
            result.add(
                "unlinked",
                Severity.INFO,
                "No links (installed with --no-links, or unlinked)",
                manual=f"{RUN} link {program.name}",
            )
        return

    def relink(paths: list[str]) -> Action:
        return Action(
            id=f"{program.name}:{ActionKind.RELINK}",
            kind=ActionKind.RELINK,
            program=program.name,
            automatic=True,
            summary=f"recreate the {program.name} links",
            paths=list(paths),
        )

    if len(missing) > 0:
        result.add(
            "link-missing",
            Severity.WARNING,
            f"{_count(missing, 'link')} missing",
            paths=missing,
            actions=(relink(missing),),
        )
    if len(stale) > 0:
        result.add(
            "link-stale",
            Severity.WARNING,
            f"{_count(stale, 'link')} pointing at the wrong file",
            paths=stale,
            actions=(relink(stale),),
        )
    for path in conflicts:
        result.add(
            "link-conflict",
            Severity.WARNING,
            "Something other than its link holds this path",
            paths=(path,),
            manual=f"inspect {shlex.quote(path)}, remove it, then run: {RUN} link {program.name}",
        )
    if desktop_state != "none":
        verb = "missing" if desktop_state == "missing" else "out of date"
        result.add(
            f"desktop-{desktop_state}",
            Severity.WARNING,
            f"The desktop entry is {verb}",
            paths=(str(desktop_path),),
            actions=(relink([str(desktop_path)]),),
        )


def _scan_root(result: Scan, programs: list[Program], whole_root: bool) -> None:
    """
    Check the install root for interrupted installs, orphans, and backups.

    Parameters
    ----------
    result : Scan
        Scan to add root-level findings and actions to.
    programs : list[Program]
        Programs in scope.
    whole_root : bool
        True also reports root-level items no program in scope owns.
    """
    by_name = {program.name: program for program in list_programs()}
    in_scope = {program.name for program in programs}
    root = config.install_dir
    if root.is_dir():
        try:
            children = sorted(root.iterdir())
        except OSError:
            children = []
        for child in children:
            if is_temp_name(child.name):
                owner = _temp_owner(child.name, by_name)
                if owner is not None and owner.name in in_scope:
                    _scan_leftover(result, owner, child)
            elif whole_root and child.is_dir() and not child.name.startswith(".") and child.name not in by_name:
                result.findings.append(
                    Finding(
                        "unknown-install-dir",
                        Severity.INFO,
                        None,
                        f"{child} belongs to no program rookery knows",
                        paths=(str(child),),
                        manual=f"inspect {shlex.quote(str(child))}, then remove it",
                    )
                )

    _scan_orphan_links(result, by_name, in_scope)

    for name in sorted(in_scope):
        desktop = config.desktop_dir / f"{name}.desktop"
        program = by_name.get(name)
        if program is not None and desktop.exists() and not program.install_dir.exists():
            result.findings.append(
                Finding(
                    "orphan-desktop-entry",
                    Severity.INFO,
                    name,
                    f"{desktop} is left from an uninstalled {name}",
                    paths=(str(desktop),),
                    manual=f"inspect {shlex.quote(str(desktop))}, then remove it",
                )
            )

    if whole_root and config.backup_dir.is_dir():
        backups = sorted(path for path in config.backup_dir.iterdir() if path.is_dir())
        if len(backups) > 0:
            size = sum(_tree_size(path) for path in backups)
            result.findings.append(
                Finding(
                    "doctor-backups",
                    Severity.INFO,
                    None,
                    f"{_count([str(p) for p in backups], 'doctor backup')} in {config.backup_dir} ({_human_size(size)})",
                    paths=tuple(str(path) for path in backups),
                    manual=f"remove the ones you no longer need from {shlex.quote(str(config.backup_dir))}",
                )
            )


def _scan_leftover(result: Scan, program: Program, leftover: Path) -> None:
    """
    Plan for a temporary tree an interrupted install of a program left in the root.

    Parameters
    ----------
    result : Scan
        Scan to add to.
    program : Program
        Program the leftover belongs to.
    leftover : Path
        The temporary tree.
    """
    recoverable = program.version_file.exists() or _parked_install(program) is not None
    if not recoverable:
        result.findings.append(
            Finding(
                "abandoned-staging",
                Severity.WARNING,
                program.name,
                f"{leftover} is left from a first install of {program.name} that never completed",
                paths=(str(leftover),),
                manual=f"inspect {shlex.quote(str(leftover))}, then remove it",
            )
        )
        return
    action_id = f"{program.name}:{ActionKind.RECOVER}"
    if not any(action.id == action_id for action in result.actions):
        result.actions.append(
            Action(
                id=action_id,
                kind=ActionKind.RECOVER,
                program=program.name,
                automatic=True,
                summary=f"finish recovering the interrupted {program.name} install",
            )
        )
    result.findings.append(
        Finding(
            "interrupted-install",
            Severity.WARNING,
            program.name,
            f"An install of {program.name} was interrupted and left {leftover.name}",
            paths=(str(leftover),),
            action_ids=(action_id,),
        )
    )


def _scan_orphan_links(result: Scan, by_name: dict[str, Program], in_scope: set[str]) -> None:
    """
    Find dangling links into the install directories of programs no longer installed.

    Parameters
    ----------
    result : Scan
        Scan to add to.
    by_name : dict[str, Program]
        Registered programs by name.
    in_scope : set[str]
        Names of the programs in scope.
    """
    candidates: list[Path] = []
    for directory in [config.bin_dir, *sorted(config.man_dir.glob("man*"))]:
        if not directory.is_dir():
            continue
        try:
            candidates.extend(path for path in directory.iterdir() if path.is_symlink())
        except OSError:
            continue
    root = config.install_dir
    for link in sorted(candidates):
        try:
            target = Path(os.readlink(link))  # noqa: PTH115 - the raw target, as written
        except OSError:
            continue
        if not target.is_absolute() or root not in target.parents or target.exists():
            continue
        name = target.relative_to(root).parts[0]
        program = by_name.get(name)
        if program is None or name not in in_scope or program.install_dir.exists():
            continue
        action = Action(
            id=f"{ActionKind.REMOVE_LINK}:{link}",
            kind=ActionKind.REMOVE_LINK,
            program=name,
            automatic=True,
            summary=f"remove the dangling {link.name} link left by {name}",
            paths=[str(link)],
        )
        result.actions.append(action)
        result.findings.append(
            Finding(
                "orphan-link",
                Severity.WARNING,
                name,
                f"{link} points into the removed {name} install",
                paths=(str(link),),
                action_ids=(action.id,),
            )
        )


# --------------------------------------------------------------------------------------
# Applying
# --------------------------------------------------------------------------------------


@dataclass
class ApplyContext:
    """
    How a run applies actions.

    Attributes
    ----------
    console : Console
        Where progress and privilege messages go.
    interactive : bool
        False never prompts; foreign-root confirmation then needs allow_foreign_root.
    allow_foreign_root : bool
        Continue without prompting when the bin directory links into another root.
    deep : bool
        Whether the run hashes every file.
    """

    console: Console
    interactive: bool
    allow_foreign_root: bool
    deep: bool


async def apply(plan: Scan, approved: set[str], context: ApplyContext) -> None:
    """
    Apply the approved actions of a scan, recording each outcome on the action.

    Each program's actions run under its lock, against a fresh scan taken there, so they
    act on the tree as it is at that moment. An approved action whose kind the fresh
    scan no longer plans has nothing left to do and counts as applied.

    Parameters
    ----------
    plan : Scan
        The scan whose actions were approved.
    approved : set[str]
        Ids of the actions to apply; the rest are marked skipped.
    context : ApplyContext
        How to apply them.
    """
    for action in plan.all_actions:
        if action.id not in approved:
            action.status = ActionStatus.SKIPPED

    by_program: dict[str, list[Action]] = {}
    for action in plan.all_actions:
        if action.id in approved and action.program is not None and action.kind is not ActionKind.REMOVE_LINK:
            by_program.setdefault(action.program, []).append(action)

    programs = {program.name: program for program in list_programs()}
    linker_state = _LinkerState()
    for name, actions in by_program.items():
        await _apply_program(programs[name], actions, context, linker_state)

    for action in plan.actions:
        if action.id in approved and action.kind is ActionKind.REMOVE_LINK:
            _run_guarded(action, functools.partial(_remove_orphan_link, action), linker_state)

    # Refresh the stat cache of every program in scope whose scan completed. The cache
    # only saves hashing on later scans, so a refresh that cannot run is skipped.
    for program_scan in plan.programs:
        scanned = not any(finding.code == "scan-error" for finding in program_scan.findings)
        if program_scan.program.name not in by_program and scanned:
            with contextlib.suppress(OSError):
                await _refresh_manifest(program_scan.program)
    linker_state.update_databases()


@dataclass
class _LinkerState:
    """
    Which system databases a run touched.

    Attributes
    ----------
    desktop : bool
        A desktop entry was written.
    man : bool
        A man page link was written or removed.
    """

    desktop: bool = False
    man: bool = False

    def update_databases(self) -> None:
        """Refresh the desktop and man databases the run changed."""
        if not self.desktop and not self.man:
            return
        linker = SystemLinker()
        if self.desktop:
            linker.update_desktop_database()
        if self.man:
            linker.update_man_database()


async def _apply_program(
    program: Program, approved: list[Action], context: ApplyContext, linker_state: _LinkerState
) -> None:
    """
    Apply one program's approved actions, recording any unexpected error on them.

    Parameters
    ----------
    program : Program
        Program to repair.
    approved : list[Action]
        Its approved actions, in run order.
    context : ApplyContext
        How to apply them.
    linker_state : _LinkerState
        Databases touched so far.
    """
    try:
        await _apply_program_actions(program, {action.kind: action for action in approved}, context, linker_state)
    except PermissionError as error:
        _settle(approved, ActionStatus.BLOCKED, str(error))
    except Exception as error:  # noqa: BLE001 - recorded on the actions; the run continues
        _settle(approved, ActionStatus.FAILED, str(error))


async def _apply_program_actions(
    program: Program, kinds: dict[ActionKind, Action], context: ApplyContext, linker_state: _LinkerState
) -> None:
    """
    Apply one program's approved actions: state first, then privilege, then the rest.

    The state is settled under the lock before anything that parses it, privilege
    planning included. Each later step works from a scan taken under the lock, and an
    approved action whose fresh counterpart now does something else, or now needs a
    decision, is blocked rather than applied on the strength of the earlier approval.

    Parameters
    ----------
    program : Program
        Program to repair.
    kinds : dict[ActionKind, Action]
        Its approved actions by kind.
    context : ApplyContext
        How to apply them.
    linker_state : _LinkerState
        Databases touched so far.
    """
    async with program_state_lock_async(program, required=True):
        # Taking the lock ran interrupted-install recovery
        if ActionKind.RECOVER in kinds:
            kinds[ActionKind.RECOVER].status = ActionStatus.APPLIED
        repair = kinds.get(ActionKind.REPAIR_STATE)
        if repair is not None:
            fresh = scan_program(program, context.deep)
            if _still_planned(repair, fresh):
                _run_guarded(repair, lambda: _repair_state(program, fresh, repair), linker_state)
            if repair.status is not ActionStatus.APPLIED:
                rest = [action for action in kinds.values() if action.status is ActionStatus.PLANNED]
                _settle(rest, ActionStatus.BLOCKED, "the state file repair did not complete")
                return

    reinstall = kinds.get(ActionKind.REINSTALL)
    relink = kinds.get(ActionKind.RELINK)
    sudo_mgr: SudoManager | None = None
    if reinstall is not None or relink is not None:
        try:
            if reinstall is not None:
                sudo_mgr = preflight(
                    context.console,
                    [program],
                    create_links=True,
                    allow_foreign_root=context.allow_foreign_root,
                    interactive=context.interactive,
                )
            else:
                require_writable_integration(
                    context.console,
                    [program],
                    allow_foreign_root=context.allow_foreign_root,
                    interactive=context.interactive,
                )
        except typer.Exit:
            gated = [action for action in (reinstall, relink) if action is not None]
            _settle(gated, ActionStatus.BLOCKED, "the privilege check failed; its reason is printed above")

    async with program_state_lock_async(program, required=True):
        fresh = scan_program(program, context.deep)
        due = reinstall is not None and reinstall.status is ActionStatus.PLANNED and _still_planned(reinstall, fresh)
        if reinstall is not None and due and await _reinstall(program, reinstall, context, sudo_mgr):
            fresh = scan_program(program, context.deep)
            # A reinstall leaves links as they were; repair the ones it broke
            follow_up = fresh.actions.get(ActionKind.RELINK)
            if follow_up is not None:
                _run_guarded(follow_up, lambda: _relink(program, fresh, follow_up, linker_state), linker_state)
                if follow_up.status is ActionStatus.FAILED:
                    reinstall.error = f"reinstalled, but relinking failed: {follow_up.error}"

        if relink is not None and relink.status is ActionStatus.PLANNED and _still_planned(relink, fresh):
            planned = fresh.actions[ActionKind.RELINK]
            # Only the paths approved, and still broken
            planned.paths = [path for path in planned.paths if path in relink.paths]
            _run_guarded(relink, lambda: _relink(program, fresh, planned, linker_state), linker_state)

        adopt = kinds.get(ActionKind.ADOPT_BASELINE)
        if adopt is not None and adopt.status is ActionStatus.PLANNED and _still_planned(adopt, fresh):
            _run_guarded(adopt, lambda: _adopt_baseline(program), linker_state)

        if reinstall is None or reinstall.status is not ActionStatus.APPLIED:
            await _refresh_manifest(program)


def _still_planned(approved: Action, fresh: ProgramScan) -> bool:
    """
    Check an approved action against the scan taken under the lock.

    Settles the action when it cannot proceed: applied when the fresh scan no longer
    needs it, blocked when the fresh action differs from what was approved.

    Parameters
    ----------
    approved : Action
        The approved action.
    fresh : ProgramScan
        Scan taken under the program's lock.

    Returns
    -------
    bool
        True when the action should run now.
    """
    current = fresh.actions.get(approved.kind)
    if current is None:
        approved.status = ActionStatus.APPLIED
        return False
    if current.automatic != approved.automatic or current.summary != approved.summary:
        approved.status = ActionStatus.BLOCKED
        approved.error = f"changed since the scan, now: {current.summary}; run doctor again"
        return False
    return True


def _settle(actions: list[Action], status: ActionStatus, error: str) -> None:
    """
    Give every still-planned action in a list a final status and reason.

    Parameters
    ----------
    actions : list[Action]
        Actions to settle.
    status : ActionStatus
        Status to give them.
    error : str
        Reason to record.
    """
    for action in actions:
        if action.status is ActionStatus.PLANNED:
            action.status = status
            action.error = error


def _run_guarded(action: Action, body: Callable[[], None], linker_state: _LinkerState) -> None:
    """
    Run a synchronous action body, recording success or the error on the action.

    Parameters
    ----------
    action : Action
        Action being applied.
    body : Callable[[], None]
        Work to run.
    linker_state : _LinkerState
        Databases touched so far.
    """
    try:
        body()
    except Exception as error:  # noqa: BLE001 - recorded on the action; the run continues
        action.status = ActionStatus.FAILED
        action.error = str(error)
    else:
        action.status = ActionStatus.APPLIED


def _repair_state(program: Program, fresh: ProgramScan, action: Action) -> None:
    """
    Write the repaired state, keeping the original bytes in a backup first.

    Parameters
    ----------
    program : Program
        Program whose state is repaired.
    fresh : ProgramScan
        Scan taken under the lock, holding the repaired state.
    action : Action
        The REPAIR_STATE action, which records the backup path.
    """
    assert fresh.repaired_state is not None
    original = program.install_dir / STATE_FILENAME
    backup = _new_backup_dir(program)
    backup.mkdir(parents=True)
    shutil.copy2(original, backup / STATE_FILENAME)
    action.backup = str(backup)
    write_program_state_atomic(program, fresh.repaired_state)


async def _reinstall(program: Program, action: Action, context: ApplyContext, sudo_mgr: SudoManager | None) -> bool:
    """
    Reinstall a program at its recorded identity, after backing up the current tree.

    Parameters
    ----------
    program : Program
        Program to reinstall.
    action : Action
        The REINSTALL action, which records the outcome and backup.
    context : ApplyContext
        How the run applies actions.
    sudo_mgr : SudoManager | None
        Validated sudo manager from the privilege check.

    Returns
    -------
    bool
        True when the reinstall succeeded.
    """
    try:
        resolution = await _reinstall_resolution(program)
        if not isinstance(program, DebProgram):
            action.backup = str(_backup_tree(program))
        # A package still installed is repaired in place; an absent one installs normally
        in_place = isinstance(program, DebProgram) and _deb_installed(program)
        with reinstall_system_packages() if in_place else contextlib.nullcontext():
            if context.interactive:
                await install_or_update_program(
                    program, resolution.version, context.console, sudo_mgr, create_links=False, resolution=resolution
                )
            else:
                with noninteractive_installs():
                    await install_or_update_program(
                        program,
                        resolution.version,
                        context.console,
                        sudo_mgr,
                        create_links=False,
                        resolution=resolution,
                    )
    except Exception as error:  # noqa: BLE001 - recorded on the action; the run continues
        action.status = ActionStatus.FAILED
        action.error = str(error)
        # A failed install leaves the previous tree in place, so its backup is redundant
        if action.backup is not None:
            discard_path(action.backup)
            action.backup = None
        return False
    action.status = ActionStatus.APPLIED
    return True


def _deb_installed(program: DebProgram) -> bool:
    """
    Report whether dpkg has a program's package installed.

    Parameters
    ----------
    program : DebProgram
        System package program.

    Returns
    -------
    bool
        True when dpkg reports the package as installed.
    """
    query = subprocess.run(
        ["dpkg-query", "-W", "-f", "${Status}", program.deb_package_name], capture_output=True, text=True, check=False
    )
    return query.returncode == 0 and query.stdout.endswith(" installed")


async def _reinstall_resolution(program: Program) -> VersionResolution:
    """
    Choose what to reinstall: the persisted identity when one is recorded, else latest.

    The persisted identity reinstalls exactly the release installed, as `update` does
    for a pinned program, without re-applying the recipe's minimum version. A pinned
    program goes through the same pinned resolution `update` uses.

    Parameters
    ----------
    program : Program
        Program to reinstall.

    Returns
    -------
    VersionResolution
        Resolution to install.

    Raises
    ------
    RuntimeError
        The program is pinned and its pin disagrees with the installed version, or the
        installed version is no longer one its version source offers.
    """
    state = program.read_state()
    if state.is_pinned:
        pinned = _pinned_resolution(state)
        if pinned is None:
            pin = state.pin.version if state.pin is not None else ""
            raise RuntimeError(
                f"the pin ({pin}) and the installed version disagree; "
                f"run `{RUN} install {program.name}@{pin} --pin` to settle it"
            )
        return pinned
    installed = state.installed
    if installed is None:
        return await program.resolve_version(None)
    if installed.source == LEGACY_SOURCE and program.version_source is not None:
        if program.supports_exact_versions():
            return await program.resolve_version(installed.version)
        # A single-version source offers only its current version, which must be this one
        latest = await program.resolve_version(None)
        if latest.version != installed.version:
            raise RuntimeError(
                f"{installed.version} can no longer be installed (rookery ships {latest.version}); "
                f"run `{RUN} update {program.name}`"
            )
        return latest
    return VersionResolution(
        requested=installed.version,
        version=installed.version,
        upstream_id=installed.upstream_id,
        source=installed.source,
        metadata=dict(installed.metadata),
    )


def _backup_tree(program: Program) -> Path:
    """
    Copy a program's whole install tree to a new backup directory.

    File contents are copied, so the backup keeps the previous bytes whatever later
    writes the old files receive. The copy lands under a `.partial` name and is renamed
    once complete, so a finished backup is never mistaken for an interrupted one.

    Parameters
    ----------
    program : Program
        Program whose tree to copy.

    Returns
    -------
    Path
        The finished backup directory.

    Raises
    ------
    RuntimeError
        The backup directory lies inside the install root.
    """
    destination = _new_backup_dir(program)
    root = config.install_dir.resolve()
    resolved = destination.resolve()
    if resolved == root or root in resolved.parents:
        raise RuntimeError(f"the backup directory {destination} lies inside the install root {root}")
    partial = destination.with_name(destination.name + ".partial")
    partial.parent.mkdir(parents=True, exist_ok=True)

    try:
        shutil.copytree(program.install_dir, partial, symlinks=True)
    except BaseException:
        discard_path(partial)
        raise
    partial.rename(destination)
    return destination


def _new_backup_dir(program: Program) -> Path:
    """
    Name a fresh backup directory for a program.

    Parameters
    ----------
    program : Program
        Program being backed up.

    Returns
    -------
    Path
        A unique, not yet created path under the backup directory.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return config.backup_dir / f"{program.name}-{stamp}-{secrets.token_hex(3)}"


def _relink(program: Program, fresh: ProgramScan, action: Action, linker_state: _LinkerState) -> None:
    """
    Create or repoint exactly the link paths an action names, then record them.

    Each path is re-checked first; a path that now holds something else is left alone.

    Parameters
    ----------
    program : Program
        Program whose links to repair.
    fresh : ProgramScan
        Scan taken under the lock, holding the expected links.
    action : Action
        The RELINK action naming the paths.
    linker_state : _LinkerState
        Databases touched so far.

    Raises
    ------
    RuntimeError
        A path changed since the scan and was left alone.
    """
    linker = SystemLinker()
    desktop_path = str(config.desktop_dir / f"{program.name}.desktop")
    written: list[LinkRecord] = []
    changed: list[str] = []
    for path in action.paths:
        if path == desktop_path:
            if fresh.desktop_entry is not None:
                linker.create_desktop_entry(program.name, fresh.desktop_entry)
                linker_state.desktop = True
            continue
        link = fresh.links.get(path)
        if link is None or _classify_link(link, program.install_dir) not in ("missing", "stale"):
            changed.append(path)
            continue
        if link.section is None:
            linker.create_binary_symlink(link.target, link.path.name)
        else:
            linker.create_man_symlink(link.target, link.section)
            linker_state.man = True
        written.append(LinkRecord(str(link.path), str(link.target)))

    if len(written) > 0:

        def record(state: ProgramState) -> None:
            paths = {record.path for record in written}
            state.links = [record for record in state.links if record.path not in paths] + written

        program.mutate_state(record)
    if len(changed) > 0:
        raise RuntimeError(f"left alone because they changed since the scan: {', '.join(changed)}")


def _adopt_baseline(program: Program) -> None:
    """
    Record a program's current files as its integrity baseline.

    Parameters
    ----------
    program : Program
        Program to record.
    """
    installed = program.read_state().installed
    version = program.read_version_file()
    upstream_id = installed.upstream_id if installed is not None else version
    write_manifest(program.install_dir, build_manifest(program.install_dir, version, upstream_id, origin="adopted"))


async def _refresh_manifest(program: Program) -> None:
    """
    Rewrite the fingerprints of files whose contents still match the manifest.

    A copy of the install root or a permission sweep moves every fingerprint, which
    has each file hashed once; recording the new fingerprints returns later scans to a
    stat pass. Entries hashed on a read whose timestamps fall inside this pass's racy
    window stay marked racy.

    Only a real install directory is refreshed; one replaced by a symlink is left to the
    scan's report.

    Parameters
    ----------
    program : Program
        Program whose manifest to refresh.

    Raises
    ------
    PermissionError
        The program's lock file cannot be opened.
    """
    install_dir = program.install_dir
    if install_dir.is_symlink() or not install_dir.is_dir() or not program.records_manifest:
        return
    async with program_state_lock_async(program, required=True):
        if install_dir.is_symlink() or not program.version_file.exists():
            return
        try:
            manifest = read_manifest(program.install_dir)
            if manifest is None:
                return
            cutoff = racy_cutoff(program.install_dir)
            verification = verify_manifest(program.install_dir, manifest, deep=False, cutoff=cutoff)
        except (OSError, ValueError):
            return
        changed = {path: entry for path, entry in verification.refreshed.items() if entry != manifest.entries.get(path)}
        if len(changed) == 0:
            return
        refreshed = Manifest(
            version=manifest.version,
            upstream_id=manifest.upstream_id,
            origin=manifest.origin,
            created_at=manifest.created_at,
            entries={**manifest.entries, **changed},
        )
        with contextlib.suppress(OSError):
            write_manifest(program.install_dir, refreshed)


def _remove_orphan_link(action: Action) -> None:
    """
    Remove a dangling link into a removed install, if it is still exactly that.

    Parameters
    ----------
    action : Action
        The REMOVE_LINK action naming the link.

    Raises
    ------
    RuntimeError
        The link changed since the scan.
    """
    link = Path(action.paths[0])
    target = Path(os.readlink(link)) if link.is_symlink() else None  # noqa: PTH115 - the raw target
    if target is None or target.exists() or config.install_dir not in target.parents:
        raise RuntimeError(f"{link} changed since the scan and was left alone")
    link.unlink()


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _expected_links(program: Program, state: ProgramState | None) -> list[ExpectedLink]:
    """
    List the links a program's install should have, including ones whose target is gone.

    Declared binaries and man pages are listed whether or not they exist, so a deleted
    file still has its link checked. A program that discovers its files at runtime falls
    back to its recorded links when discovery fails; otherwise records play no part, so
    a command a later release dropped is not expected back.

    Parameters
    ----------
    program : Program
        Program to list links for.
    state : ProgramState | None
        The program's state, for recorded links.

    Returns
    -------
    list[ExpectedLink]
        Expected links in manifest order.
    """
    recorded = [
        (Path(record.path), Path(record.target))
        for record in (state.links if state is not None else [])
        if program.install_dir in Path(record.target).parents
    ]
    links: list[ExpectedLink] = []
    try:
        binaries = program.get_binary_paths()
    except FileNotFoundError:
        if len(program.binary_files) > 0:
            binaries = [program.install_dir / path for path in program.binary_files]
        else:
            binaries = [target for path, target in recorded if path.parent == config.bin_dir]
    for binary in binaries:
        links.append(ExpectedLink(config.bin_dir / binary.name, binary, None))
    try:
        pages = program.get_man_pages()
    except FileNotFoundError:
        if len(program.man_page_files) > 0:
            pages = {section: program.install_dir / path for section, path in program.man_page_files.items()}
        else:
            pages = {
                f"{path.parent.name}:{path.name}": target
                for path, target in recorded
                if path.parent.parent == config.man_dir
            }
    for section, page in pages.items():
        links.append(ExpectedLink(config.man_dir / section.partition(":")[0] / page.name, page, section))
    return links


def _classify_link(link: ExpectedLink, install_dir: Path) -> str:
    """
    Classify what occupies an expected link path.

    Parameters
    ----------
    link : ExpectedLink
        The expected link.
    install_dir : Path
        The program's install directory.

    Returns
    -------
    str
        "ok" (pointing at the target, even one that is gone), "missing", "stale" (a
        symlink into this install at another target), or "conflict" (a regular file, a
        directory, or a symlink elsewhere).
    """
    path = link.path
    if not path.is_symlink():
        return "missing" if not path.exists() else "conflict"
    written = os.readlink(path)  # noqa: PTH115 - the raw target, as written
    if written == str(link.target):
        # Dangling only when the target file is gone, which the payload check reports
        return "ok"
    raw = Path(written)
    target = raw if raw.is_absolute() else path.parent / raw
    try:
        if target.exists() and link.target.exists() and target.resolve() == link.target.resolve():
            return "ok"
    except OSError:
        pass
    if target == install_dir or install_dir in target.parents:
        return "stale"
    return "conflict"


def _holds_link(path: Path, target: str) -> bool:
    """
    Report whether a path is a symlink pointing at a target, as written.

    Parameters
    ----------
    path : Path
        Link path.
    target : str
        Expected target.

    Returns
    -------
    bool
        True when the link exists and points at the target.
    """
    return path.is_symlink() and os.readlink(path) == target  # noqa: PTH115 - the raw target


def _desktop_is_current(path: Path, entry: dict[str, str]) -> bool:
    """
    Report whether a desktop entry file holds exactly what an entry renders to.

    Parameters
    ----------
    path : Path
        Desktop entry file.
    entry : dict[str, str]
        Expected fields.

    Returns
    -------
    bool
        True when the file matches.
    """
    try:
        return path.read_bytes() == _render_desktop_entry(entry).encode()
    except OSError:
        return False


def _parked_install(program: Program) -> Path | None:
    """
    Find a complete previous install an interrupted install parked beside the root.

    Parameters
    ----------
    program : Program
        Program to look for.

    Returns
    -------
    Path | None
        The parked tree holding `.version`, or None.
    """
    for path in config.install_dir.glob(f".{program.name}.previous.*.tmp"):
        if is_temp_name(path.name) and (path / ".version").exists():
            return path
    return None


def _temp_owner(name: str, by_name: dict[str, Program]) -> Program | None:
    """
    Name the program a temporary tree in the install root belongs to.

    Parameters
    ----------
    name : str
        Temporary entry name, `.<program>.<hex>.tmp` or `.<program>.previous.<hex>.tmp`.
    by_name : dict[str, Program]
        Registered programs by name.

    Returns
    -------
    Program | None
        The owning program, or None.
    """
    stem = name[1:].rsplit(".", 2)[0]
    return by_name.get(stem.removesuffix(".previous"))


def _reinstall_action(program: Program, version: str | None, automatic: bool, why: str = "") -> Action:
    """
    Build a REINSTALL action.

    Parameters
    ----------
    program : Program
        Program to reinstall.
    version : str | None
        Version it reinstalls, None for latest.
    automatic : bool
        Whether `--fix` applies it.
    why : str
        Clause appended to the summary, by default empty.

    Returns
    -------
    Action
        The action.
    """
    target = f"{program.name} {version}" if version is not None else f"the latest {program.name}"
    summary = f"reinstall {target}" + (f" {why}" if why != "" else "")
    return Action(
        id=f"{program.name}:{ActionKind.REINSTALL}",
        kind=ActionKind.REINSTALL,
        program=program.name,
        automatic=automatic,
        summary=summary,
    )


def _count(items: list[str], noun: str) -> str:
    """
    Phrase a count with its noun, pluralized.

    Parameters
    ----------
    items : list[str]
        Items counted.
    noun : str
        Singular noun.

    Returns
    -------
    str
        "1 file", "3 files".
    """
    return f"{len(items)} {noun}" + ("" if len(items) == 1 else "s")


def _tree_size(path: Path) -> int:
    """
    Sum the sizes of regular files beneath a directory, counting each inode once.

    Parameters
    ----------
    path : Path
        Directory to measure.

    Returns
    -------
    int
        Total bytes.
    """
    seen: set[tuple[int, int]] = set()
    total = 0
    for directory, _, names in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                st = (Path(directory) / name).lstat()
                if (st.st_dev, st.st_ino) not in seen:
                    seen.add((st.st_dev, st.st_ino))
                    total += st.st_size
    return total


def _human_size(size: int) -> str:
    """
    Format a byte count for people.

    Parameters
    ----------
    size : int
        Bytes.

    Returns
    -------
    str
        Such as "1.3 GB".
    """
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def shown_paths(finding: Finding) -> str:
    """
    Summarize a finding's paths for a terminal line.

    Parameters
    ----------
    finding : Finding
        Finding to summarize.

    Returns
    -------
    str
        Up to three paths, then "+N more"; empty when the finding has none.
    """
    paths = list(finding.paths)
    if len(paths) == 0:
        return ""
    shown = ", ".join(paths[:_SHOWN_PATHS])
    return shown + (f", +{len(paths) - _SHOWN_PATHS} more" if len(paths) > _SHOWN_PATHS else "")
