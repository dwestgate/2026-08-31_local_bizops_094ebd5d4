"""Fail-closed target-local adapter registry and subprocess transport."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .adapter_protocol import (
    DiscoveredCandidate,
    OperationRequest,
    OperationResult,
    PlannedAction,
)
from .adapter_validation import FORMULA_MARKER, bounded_redacted
from .errors import AdapterProtocolError
from .models import CheckpointStatus

__all__ = [
    "AdapterRegistry",
    "DiscoveredCandidate",
    "OperationRequest",
    "OperationResult",
    "PlannedAction",
    "invoke_adapter",
    "resolve_long_lived_python",
]


class AdapterRegistry:
    """Closed mapping from reviewed flow runners to target-local vectors."""

    def __init__(self, *, target: Path, base_python: Path | None = None) -> None:
        self.target = target
        self.base_python = base_python

    def command_for(self, runner: str) -> tuple[str, ...] | None:
        if runner == "bootstrap":
            bootstrap = self.target / "bootstrap.py"
            if self.base_python is not None and bootstrap.is_file():
                return (str(self.base_python), str(bootstrap), "--operation-adapter")
            return None
        adapter_module = (
            self.target
            / "plugins"
            / "github_midwife_plugin"
            / "src"
            / "github_midwife_plugin"
            / "setup_adapter.py"
        )
        target_python = self.target / ".venv" / "bin" / "python3"
        target_runners = {
            "external_cli",
            "genesis",
            "hydration",
            "platform_process",
            "system",
            "system_settings",
        }
        if (
            runner in target_runners
            and target_python.is_file()
            and adapter_module.is_file()
        ):
            return (
                str(target_python),
                "-m",
                "github_midwife_plugin.setup_adapter",
            )
        return None

    def refresh_base_python(self) -> Path | None:
        """Retain a bootstrap-selected interpreter or resolve one when absent."""
        if self.base_python is None:
            self.base_python = resolve_long_lived_python()
        return self.base_python


_PYTHON_RUNTIME_OPERATION_ID = "install_python_runtime"
_PYTHON_RUNTIME_OPERATION_REF = "setup::python.install_313"
_HOMEBREW_CANDIDATES = (
    "/opt/homebrew/bin/brew",
    "/usr/local/bin/brew",
)
_PYTHON_RUNTIME_INSTALLER_ARGS = ("install", "python@3.13")
_PYTHON_RUNTIME_PREFIX_ARGS = ("--prefix", "python@3.13")


def _is_python_runtime_bootstrap(request: OperationRequest, runner: str) -> bool:
    return (
        runner == "bootstrap"
        and request.operation_id == _PYTHON_RUNTIME_OPERATION_ID
        and request.operation_ref == _PYTHON_RUNTIME_OPERATION_REF
    )


def _python_runtime_result(
    request: OperationRequest,
    *,
    status: CheckpointStatus,
    error_kind: str | None = None,
    retry_safe: bool = True,
    exit_code: int | None = 0,
    planned_actions: tuple[PlannedAction, ...] = (),
    repair: str | None = None,
) -> OperationResult:
    return OperationResult(
        request.request_id,
        request.operation_id,
        request.phase,
        request.probe_purpose,
        status,
        error_kind,
        retry_safe,
        exit_code,
        False,
        0,
        "",
        "",
        planned_actions,
        (),
        (),
        repair,
    )


def _brew_candidate_works(candidate: str, *, timeout_seconds: int) -> bool:
    if not Path(candidate).is_absolute():
        return False
    try:
        completed = subprocess.run(  # noqa: S603 - candidate is closed and absolute
            [candidate, "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def resolve_brew_executable(*, timeout_seconds: int) -> str | None:
    """Resolve and validate Homebrew through PATH and standard keg locations."""
    candidates = (shutil.which("brew"), *_HOMEBREW_CANDIDATES)
    for candidate in dict.fromkeys(item for item in candidates if item is not None):
        if _brew_candidate_works(candidate, timeout_seconds=timeout_seconds):
            return candidate
    return None


def _select_installed_homebrew_python(
    request: OperationRequest,
    brew: str,
) -> Path | None:
    """Select and validate only the reviewed Python formula path after install."""
    try:
        completed = subprocess.run(  # noqa: S603 - fixed reviewed command vector
            [brew, *_PYTHON_RUNTIME_PREFIX_ARGS],
            capture_output=True,
            check=False,
            text=True,
            timeout=request.timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    prefix = Path(completed.stdout.strip())
    if not prefix.is_absolute():
        return None
    candidate = prefix / "bin" / "python3.13"
    manager_prefix = Path(sys.prefix).resolve(strict=False)
    if not _eligible_python(candidate, candidate.resolve(strict=False), manager_prefix):
        return None
    return candidate if _is_python_313(candidate) else None


def _bootstrap_python_runtime(
    registry: AdapterRegistry,
    request: OperationRequest,
) -> OperationResult:
    """Run the one reviewed pre-interpreter installer, then enter the closed adapter."""
    selected = resolve_long_lived_python()
    if selected is not None:
        registry.base_python = selected
        return invoke_adapter(registry, runner="bootstrap", request=request)
    brew = resolve_brew_executable(timeout_seconds=request.timeout_seconds)
    if brew is None:
        return OperationResult.blocked(
            request,
            error_kind="homebrew_missing",
            repair="Install Homebrew from its reviewed official distribution path, then resume.",
        )
    if request.phase == "probe":
        action = PlannedAction(
            "python.install_homebrew_formula",
            "Install Homebrew Python 3.13",
            "package_install",
            "homebrew:python@3.13",
            True,
            "python_runtime_resolution_required",
        )
        return _python_runtime_result(
            request,
            status=CheckpointStatus.PENDING,
            planned_actions=(action,),
            repair="Approve the reviewed Homebrew Python 3.13 installation action.",
        )
    try:
        completed = subprocess.run(  # noqa: S603 - fixed reviewed command vector
            [brew, *_PYTHON_RUNTIME_INSTALLER_ARGS],
            capture_output=True,
            check=False,
            text=True,
            timeout=request.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return _python_runtime_result(
            request,
            status=CheckpointStatus.FAILED,
            error_kind="python_runtime_install_timeout",
            retry_safe=True,
            exit_code=None,
            repair="Retry the approved Homebrew Python 3.13 installation action.",
        )
    except OSError:
        return _python_runtime_result(
            request,
            status=CheckpointStatus.FAILED,
            error_kind="python_runtime_install_unavailable",
            retry_safe=True,
            exit_code=None,
            repair="Repair the Homebrew executable and retry the approved Python installation action.",
        )
    if completed.returncode != 0:
        return _python_runtime_result(
            request,
            status=CheckpointStatus.FAILED,
            error_kind="python_runtime_install_failed",
            retry_safe=True,
            exit_code=completed.returncode,
            repair="Inspect the Homebrew Python 3.13 installation failure and retry the approved action.",
        )
    selected = _select_installed_homebrew_python(request, brew)
    if selected is None:
        return _python_runtime_result(
            request,
            status=CheckpointStatus.FAILED,
            error_kind="python_runtime_resolution_failed",
            retry_safe=True,
            exit_code=0,
            repair="Verify Homebrew installed an eligible Python 3.13 outside the manager formula keg, then resume.",
        )
    registry.base_python = selected
    return invoke_adapter(registry, runner="bootstrap", request=request)


def invoke_adapter(
    registry: AdapterRegistry,
    *,
    runner: str,
    request: OperationRequest,
) -> OperationResult:
    request.validate()
    command = registry.command_for(runner)
    if command is None:
        if registry.base_python is None and _is_python_runtime_bootstrap(request, runner):
            return _bootstrap_python_runtime(registry, request)
        return OperationResult.blocked(
            request,
            error_kind="adapter_missing",
            repair=f"Install the reviewed {runner!r} target-local adapter and resume.",
        )
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - vector comes from closed registry
            list(command),
            input=json.dumps(request.to_dict(), sort_keys=True, separators=(",", ":")),
            capture_output=True,
            check=False,
            text=True,
            timeout=request.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        elapsed = int((time.monotonic() - started) * 1000)
        return _timeout_result(request, elapsed)
    elapsed = int((time.monotonic() - started) * 1000)
    if completed.returncode != 0:
        return _exit_result(request, completed, elapsed)
    try:
        raw: object = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AdapterProtocolError(
            f"adapter stdout is not one JSON result: {exc}"
        ) from exc
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        raise AdapterProtocolError("adapter stdout must be one JSON object")
    return OperationResult.from_dict(raw, request)


def _timeout_result(request: OperationRequest, elapsed: int) -> OperationResult:
    return OperationResult(
        request.request_id,
        request.operation_id,
        request.phase,
        request.probe_purpose,
        CheckpointStatus.FAILED,
        "adapter_timeout",
        False,
        None,
        True,
        elapsed,
        "",
        "",
        (),
        (),
        (),
        "Inspect the target-local adapter and retry after resolving the timeout.",
    )


def _exit_result(
    request: OperationRequest,
    completed: subprocess.CompletedProcess[str],
    elapsed: int,
) -> OperationResult:
    return OperationResult(
        request.request_id,
        request.operation_id,
        request.phase,
        request.probe_purpose,
        CheckpointStatus.FAILED,
        "adapter_exit_error",
        False,
        completed.returncode,
        False,
        elapsed,
        bounded_redacted(completed.stdout),
        bounded_redacted(completed.stderr),
        (),
        (),
        (),
        "Inspect the redacted adapter diagnostics and repair the target-local operation.",
    )


def resolve_long_lived_python() -> Path | None:
    """Resolve Python 3.13 outside the manager formula keg and execute it."""

    candidates = [
        Path("/opt/homebrew/bin/python3.13"),
        Path("/usr/local/bin/python3.13"),
    ]
    discovered = shutil.which("python3.13")
    if discovered:
        candidates.append(Path(discovered))
    manager_prefix = Path(sys.prefix).resolve(strict=False)
    for candidate in candidates:
        resolved = candidate.resolve(strict=False)
        if not _eligible_python(candidate, resolved, manager_prefix):
            continue
        if _is_python_313(candidate):
            return candidate
    return None


def _eligible_python(candidate: Path, resolved: Path, manager_prefix: Path) -> bool:
    return (
        candidate.is_file()
        and FORMULA_MARKER not in str(candidate)
        and manager_prefix not in resolved.parents
    )


def _is_python_313(candidate: Path) -> bool:
    try:
        result = subprocess.run(
            [str(candidate), "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = f"{result.stdout} {result.stderr}".strip()
    return result.returncode == 0 and output.startswith("Python 3.13")
