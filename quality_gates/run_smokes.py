#!/usr/bin/env python3
"""Run the gate-eligible smoke suite listed in ``gate_smokes.txt``.

Project policy is no pytest: smokes are standalone scripts with an
``if __name__ == "__main__"`` entry point that exit 0 on pass, the dedicated
SKIP code on a disclosed, non-blocking dependency gap (see ``_SKIP_EXIT_CODE``
below), and any other non-zero on genuine fail. This runner executes each
smoke named in the tracked register ``quality_gates/gate_smokes.txt`` (one
repo-relative path per line; ``#`` comments and blank lines ignored), with a
per-smoke timeout, and aggregates the verdicts. It is the behavioral half of
the commit gate — the static gates live in ``code_quality_check.py``; this
runs the smokes.

The register is a tracked, growing allowlist (it mirrors the god-class / radon
allowlists): a smoke gates only once it is listed here, so adding a smoke to the
gate is an explicit, reviewable act and the gate never silently broadens to
smokes that need a live platform — with one ratified exception class (GTE-09,
Coordinator-Day Q2): a smoke whose load-bearing proof genuinely requires a live
external dependency may register if it fails LOUD on an unreachable dependency
(see quality_gates/gate_smokes.txt's header for the full statement).

Skip visibility (2026-08-08, undeclared-dependency audit follow-on:
workbench/2026-08-08_undeclared_system_dependencies_findings_d3-impl.md):
before this, a smoke that self-skipped on a missing OPTIONAL tool (printing
"SKIP" and returning normally, exit 0) was indistinguishable from a smoke
that genuinely ran and passed — this runner determined pass/fail purely from
the process exit code and never surfaced a passing smoke's own stdout, so
the skip text was captured and silently discarded. The aggregate "N/M
passed" figure was therefore an upper bound on real coverage, not a
statement of it. A smoke now signals a disclosed, non-blocking skip by
exiting with ``_SKIP_EXIT_CODE`` (77) instead of 0 — the reserved SKIP exit
code from the automake/Meson/CTest test-tooling convention, chosen
deliberately for that portability precedent rather than invented fresh, and
verified against every currently gate-registered smoke's own exit codes to
carry zero collision risk (none use anything but 0/1 today). REPORTING a
skip and treating it as FATAL are separate concerns: this runner always
reports passed/skipped/failed counts distinctly; whether a skip should fail
the *suite* is caller policy via ``--fail-on-skip`` (default: tolerant — the
normal commit gate accepts a disclosed skip; a future hermeticity/seal check
against a born clone, where a skip IS the hollow-gate condition, passes
``--fail-on-skip`` to make it fatal there without this runner needing two
copies of itself).

Concurrency (2026-08-30, lane-fable-parallelize-run-smokes): smokes run in a
bounded thread pool (``--jobs``, default ``_DEFAULT_JOBS``); each worker thread
only spawns and waits on one smoke subprocess, so threads are the right tool —
the parallelism is between child processes, not Python bytecode. Results are
PRINTED in register order regardless of completion order, so per-smoke
attribution and the output format are unchanged from the serial runner; a
smoke's stdout/stderr is still captured and reported individually. The one
measured hazard of intra-battery concurrency is smokes holding host-exclusive
resources (fixed TCP ports, the host tmux server, the shared venv itself) —
the same contention class already filed cross-lane as GTE-16/GTE-17 in the
workbench backlog. Two escapes exist, each naming the specific resource
it isolates: smokes that contend only with EACH OTHER share an
``_EXCLUSIVE_GROUPS`` chain (sequential on one worker, concurrent with the
rest), and smokes whose resource the whole suite shares are named in
``_SERIAL_ONLY`` and run one at a time BEFORE the pool starts, while no other
smoke is running at all; their results are cached and printed at their true
register slots during the ordered walk. The suite's result set is identical
to a fully serial run either way. ``--jobs 1`` degenerates to one worker
(plus the same serial-only phase) for diagnosis of suspected
concurrency-induced flakes.

Exit codes:
  0 - every listed smoke passed (skips, if any, did not trip --fail-on-skip)
  1 - one or more smokes failed, timed out, is a missing path, or (only with
      --fail-on-skip) one or more smokes skipped

Usage:
  .venv/bin/python3 quality_gates/run_smokes.py [--register PATH] [--timeout S] [--list] [--fail-on-skip] [--jobs N]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Literal

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_REGISTER = Path(__file__).resolve().parent / "gate_smokes.txt"
_DEFAULT_TIMEOUT = 120

# The automake/Meson/CTest SKIP_RETURN_CODE convention — a smoke exits this
# code to report a disclosed, non-blocking dependency gap. Chosen for that
# portability precedent, not invented fresh. See the module docstring's
# "Skip visibility" section for the full rationale and the collision check.
_SKIP_EXIT_CODE = 77

# Worker-pool width. Smokes are subprocess-bound (the pool threads just wait on
# children), so this is really "how many smoke processes share the host at
# once"; the cap keeps concurrent live-DB smokes comfortably inside Postgres's
# connection budget and avoids CPU oversubscription from the handful of
# venv-building smokes.
_DEFAULT_JOBS = min(12, os.cpu_count() or 1)

# Smokes that hold a HOST-EXCLUSIVE resource for their whole run and therefore
# cannot share the host with ANY concurrently-running smoke. They are excluded
# from the worker pool and run one at a time before it starts, so the suite's
# result set stays identical to a fully serial run. Each entry names the specific
# resource measured, not a guess — the same contention class is already filed
# cross-lane as GTE-16/GTE-17 in the workbench backlog; when those land as
# per-run-unique resources, the corresponding entry here can be removed.
_SERIAL_ONLY: tuple[str, ...] = (
    # Shells out to REAL `pip install -e` / `pip uninstall` against the shared
    # repo venv three times per run — rewrites the __editable__ .pth site
    # configuration every pooled smoke's freshly-spawned interpreter would be
    # reading mid-flight.
    "ananta/tests/lifecycle_management_service/set_plugin_enabled_reenable_smoke.py",
    # Real-tmux tier spawns an actual session under a FIXED name
    # (agi-realtmux01) on the host-global tmux server, and the spawn
    # backgrounds a live solet-bridge watch sidecar whose registration row is
    # visible to any concurrently-running smoke that reads live fleet state.
    # GTE-17's fix (transport=mcp, no sidecar) makes this poolable; until it
    # lands this stays serial.
    "plugins/agent_messaging_plugin/tests/tmux_adapter_smoke.py",
    # Both exercise existing_solet_diagnostics' pinned static read, whose
    # stability predicate re-stats EVERY ancestor directory of the fixture —
    # including the shared macOS per-user temp root — and reports "artifact
    # changed while it was inspected" when any concurrent process creates or
    # deletes a temp entry there (measured: 3 such flips across 5 pooled
    # batteries, zero serial). The contended resource is the host-shared
    # temp directory's metadata, i.e. the whole suite; poolable only if the
    # predicate stops spanning shared ancestors or the fixtures move off the
    # shared temp root.
    "solet_cli/tests/inspect_command_smoke.py",
    "solet_cli/tests/existing_solet_diagnostic_smoke.py",
)
_SERIAL_ONLY_SET = frozenset(_SERIAL_ONLY)

# Smokes that conflict ONLY WITH EACH OTHER: every smoke in a group contends
# for the same fixed resource that no smoke outside the group touches, so the
# whole group is chained onto a single pool worker (sequential within the
# group, concurrent with everything else). Cheaper than _SERIAL_ONLY, which
# is reserved for resources the entire suite shares.
_EXCLUSIVE_GROUPS: tuple[tuple[str, ...], ...] = (
    # The swap family shares two fixed resources no smoke outside it touches:
    # TCP ports 50001/50002 (_BLUE_TEST_PORT/_GREEN_TEST_PORT — bound by
    # swap_round_trip_smoke, and again by its scratch-cleanup pair, which
    # re-runs it as a child process; GTE-16), and the pending-finisher record
    # for the fixture solet name "smoke" at the REAL
    # ~/.ananta/runtime/smoke.pending_finisher.json — swap_round_trip and
    # cutover_failure write it through production machinery and
    # rollback_release unlinks it in cleanup (measured: cutover_failure lost
    # its .tmp mid-os.replace when pooled alongside rollback_release). The
    # other solet_name="smoke" deployment smokes drive recording-stub routers
    # and never reach the runtime dir; complete_swap_crash_consistency uses
    # per-scenario-unique solet names.
    (
        "plugins/macos_self_deployment_plugin/tests/swap_round_trip_smoke.py",
        "plugins/macos_self_deployment_plugin/tests/swap_round_trip_scratch_cleanup_smoke.py",
        "plugins/macos_self_deployment_plugin/tests/cutover_failure_smoke.py",
        "plugins/macos_self_deployment_plugin/tests/rollback_release_smoke.py",
    ),
)

_Verdict = Literal["passed", "skipped", "failed"]


def _venv_python() -> Path:
    """Return the repo venv interpreter, failing loud if it is absent."""
    candidate = _REPO_ROOT / ".venv" / "bin" / "python3"
    if not candidate.exists():
        raise FileNotFoundError(f"repo venv interpreter not found: {candidate}")
    return candidate


def _require_solet_name() -> str:
    """Fail closed ONCE, here, when ``SOLET_NAME`` is unset.

    Many smokes resolve the platform identity at import time and fail closed
    without it, so an unset variable turns a suite run into a wall of unrelated
    tracebacks whose shared cause is invisible -- the failure signature reads as
    a broken platform rather than a missing export. Checking at the entry point
    turns that into one discoverable message before any smoke is spawned.

    The wording is bootstrap.py's, deliberately: the platform already states
    this requirement there, and a second phrasing of the same requirement is a
    divergence waiting to rot. Presence only -- name VALIDATION belongs at
    genesis (bootstrap.py), and duplicating the pattern here would be the same
    divergence in another form.
    """
    name = os.environ.get("SOLET_NAME", "").strip()
    if not name:
        raise RuntimeError(
            "SOLET_NAME env var is required -- it is this solet's "
            "database name (database per solet, named after it). The "
            "driving agent must export it before running the smoke suite: "
            "SOLET_NAME=<name> .venv/bin/python3 quality_gates/run_smokes.py"
        )
    return name


def _read_register(register: Path) -> list[str]:
    """Parse the register into a list of repo-relative smoke paths."""
    if not register.exists():
        raise FileNotFoundError(f"gate-smoke register not found: {register}")
    entries: list[str] = []
    for raw in register.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            entries.append(line)
    return entries


def _run_one(python: Path, smoke: Path, timeout: int) -> tuple[_Verdict, str]:
    """Run a single smoke; return (verdict, captured_output).

    Verdict is "skipped" ONLY on the dedicated ``_SKIP_EXIT_CODE`` — every
    other non-zero code (including a timeout) is "failed", never silently
    folded into "skipped". A smoke choosing to exit 77 for reasons other than
    a genuine disclosed gap is a smoke misusing the convention, not something
    this runner can or should second-guess.
    """
    try:
        proc = subprocess.run(
            [str(python), str(smoke)],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "failed", f"TIMEOUT after {timeout}s"
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode == 0:
        return "passed", output
    if proc.returncode == _SKIP_EXIT_CODE:
        return "skipped", output
    return "failed", output


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the gate-eligible smoke suite.")
    parser.add_argument("--register", type=Path, default=_DEFAULT_REGISTER)
    parser.add_argument("--timeout", type=int, default=_DEFAULT_TIMEOUT)
    parser.add_argument("--list", action="store_true", help="List the register and exit.")
    parser.add_argument(
        "--jobs",
        type=int,
        default=_DEFAULT_JOBS,
        help=(
            "Worker-pool width for pool-eligible smokes (default: "
            f"{_DEFAULT_JOBS} on this host). The _SERIAL_ONLY holders of "
            "host-exclusive resources always run one at a time before the "
            "pool starts, whatever this is set to; 1 runs everything "
            "serially."
        ),
    )
    parser.add_argument(
        "--fail-on-skip",
        action="store_true",
        help=(
            "Treat any skipped smoke as a suite failure. Off by default (the "
            "commit gate tolerates a disclosed skip); a hermeticity/seal check "
            "against a born clone should pass this, since a skip there IS the "
            "hollow-gate condition being checked for."
        ),
    )
    return parser.parse_args()


def _run_timed(python: Path, entry: str, timeout: int) -> tuple[_Verdict, str, float]:
    """Run one smoke; return ``(verdict, output, elapsed_seconds)``."""
    start = time.monotonic()
    verdict, output = _run_one(python, _REPO_ROOT / entry, timeout)
    return verdict, output, time.monotonic() - start


def _report_result(
    entry: str,
    verdict: _Verdict,
    output: str,
    elapsed: float,
    skipped: list[str],
    failures: list[str],
) -> None:
    """Print one smoke's verdict line (serial runner's exact format)."""
    label = {"passed": "ok", "skipped": "SKIP", "failed": "FAIL"}[verdict]
    print(f"  {label:7} {entry}  ({elapsed:.1f}s)")
    if verdict == "passed":
        return
    (skipped if verdict == "skipped" else failures).append(entry)
    tail = "\n    ".join(output.strip().splitlines()[-12:])
    print(f"    {tail}")


def _schedule_units(pooled: list[str]) -> list[tuple[str, ...]]:
    """Coalesce ``pooled`` into scheduling units: one smoke, or one
    ``_EXCLUSIVE_GROUPS`` chain run sequentially by whichever worker picks it
    up. Group members keep their register-order slot in the printed output
    either way."""
    grouped: dict[str, tuple[str, ...]] = {
        member: group for group in _EXCLUSIVE_GROUPS for member in group
    }
    units: list[tuple[str, ...]] = []
    seen_groups: set[tuple[str, ...]] = set()
    for entry in pooled:
        group = grouped.get(entry)
        if group is None:
            units.append((entry,))
        elif group not in seen_groups:
            seen_groups.add(group)
            units.append(tuple(member for member in group if member in pooled))
    return units


def _run_suite(
    python: Path, entries: list[str], timeout: int, jobs: int
) -> tuple[list[str], list[str], list[str]]:
    """Run every smoke in ``entries``; return ``(skipped, failures, missing)`` path lists.

    The ``_SERIAL_ONLY`` holders of host-exclusive resources run FIRST, one at
    a time, before the pool exists — no other smoke is running during any of
    them — and their results are cached. Pool-eligible smokes then run on a
    bounded ``jobs``-wide thread pool. Printing walks the register in its own
    order — MISSING lines, cached serial results, and pooled results each
    appear at their true register slot, in the serial runner's exact per-smoke
    format — so neither completion order nor scheduling phase ever leaks into
    the output.
    """
    skipped: list[str] = []
    failures: list[str] = []
    missing: list[str] = []
    print(f"Running {len(entries)} gate-eligible smokes (timeout {timeout}s each)\n")
    present = [entry for entry in entries if (_REPO_ROOT / entry).exists()]
    present_set = set(present)
    pooled = [entry for entry in present if entry not in _SERIAL_ONLY_SET]
    serial_results = {
        entry: _run_timed(python, entry, timeout)
        for entry in present
        if entry in _SERIAL_ONLY_SET
    }

    def _run_unit(unit: tuple[str, ...]) -> list[tuple[_Verdict, str, float]]:
        return [_run_timed(python, entry, timeout) for entry in unit]

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures: dict[str, tuple[Future[list[tuple[_Verdict, str, float]]], int]] = {}
        for unit in _schedule_units(pooled):
            future = pool.submit(_run_unit, unit)
            for index, entry in enumerate(unit):
                futures[entry] = (future, index)
        _walk_register(
            entries, present_set, serial_results, futures, skipped, failures, missing,
        )
    return skipped, failures, missing


def _walk_register(
    entries: list[str],
    present_set: set[str],
    serial_results: dict[str, tuple[_Verdict, str, float]],
    futures: dict[str, tuple[Future[list[tuple[_Verdict, str, float]]], int]],
    skipped: list[str],
    failures: list[str],
    missing: list[str],
) -> None:
    """Print every register row at its true slot: MISSING lines, cached
    serial-only results, and pooled results (blocking on each pooled future
    in register order) all interleave exactly where the register puts them."""
    for entry in entries:
        if entry not in present_set:
            missing.append(entry)
            print(f"  MISSING  {entry}")
        elif entry in serial_results:
            _report_result(entry, *serial_results[entry], skipped, failures)
        else:
            future, index = futures[entry]
            _report_result(entry, *future.result()[index], skipped, failures)


def _summarize(
    total: int,
    skipped: list[str],
    failures: list[str],
    missing: list[str],
    *,
    fail_on_skip: bool,
) -> int:
    """Print the aggregate verdict; return the process exit code.

    Skips are ALWAYS reported distinctly from passes — never folded into the
    passed count. Whether they trip the exit code is the one policy knob
    (``fail_on_skip``); everything else about the reporting is unconditional.
    """
    passed = total - len(skipped) - len(failures) - len(missing)
    print(f"\nsmokes: {passed}/{total} passed, {len(skipped)}/{total} skipped")
    if skipped:
        print(f"skipped: {len(skipped)} ({', '.join(skipped)})")
    if missing:
        print(f"missing: {len(missing)} ({', '.join(missing)})")
    if failures:
        print(f"failed: {len(failures)} ({', '.join(failures)})")
    blocking_skips = fail_on_skip and bool(skipped)
    if blocking_skips:
        print("--fail-on-skip: skips above are treated as failures for this run.")
    return 1 if (failures or missing or blocking_skips) else 0


def main() -> int:
    args = _parse_args()
    entries = _read_register(args.register)
    if args.list:
        print("\n".join(entries))
        return 0
    _require_solet_name()
    skipped, failures, missing = _run_suite(_venv_python(), entries, args.timeout, args.jobs)
    return _summarize(
        len(entries), skipped, failures, missing, fail_on_skip=args.fail_on_skip,
    )


if __name__ == "__main__":
    raise SystemExit(main())
