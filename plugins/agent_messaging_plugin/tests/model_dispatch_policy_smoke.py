#!/usr/bin/env python3
"""Focused fail-closed tests for the declarative model dispatch policy."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin import model_dispatch_policy as policy  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _raises_code(callback: object) -> str:
    try:
        assert callable(callback)
        callback()
    except policy.DispatchPolicyError as exc:
        return exc.code
    return ""


def test_missing_and_malformed_policy_refuse() -> None:
    original = policy._POLICY_PATH  # noqa: SLF001 -- red mutation fixture
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "missing.json"
        try:
            policy._POLICY_PATH = path  # type: ignore[misc]  # noqa: SLF001
            _check(
                _raises_code(lambda: policy.load_dispatch_policy()) == "dispatch_policy_unavailable",
                "missing policy refuses at first use",
            )
            path.write_text("{not json", encoding="utf-8")
            _check(
                _raises_code(lambda: policy.load_dispatch_policy()) == "dispatch_policy_unavailable",
                "malformed policy refuses at first use",
            )
        finally:
            policy._POLICY_PATH = original  # type: ignore[misc]  # noqa: SLF001


def test_red_mutation_deleting_fix_row_makes_fix_refuse() -> None:
    original = policy._POLICY_PATH  # noqa: SLF001 -- red mutation fixture
    source = json.loads(original.read_text(encoding="utf-8"))
    del source["dispatch_kinds"]["fix"]
    with tempfile.TemporaryDirectory() as raw:
        path = Path(raw) / "policy.json"
        path.write_text(json.dumps(source), encoding="utf-8")
        try:
            policy._POLICY_PATH = path  # type: ignore[misc]  # noqa: SLF001
            _check(
                _raises_code(
                    lambda: policy.validate_spawn_dispatch(
                        dispatch_kind="fix", agent_runtime="codex", model="gpt-5.6-terra",
                        reviewed_report_vendor="", pair_id="",
                    ),
                ) == "dispatch_policy_invalid",
                "red mutation deleting the fix row refuses fix dispatch",
            )
        finally:
            policy._POLICY_PATH = original  # type: ignore[misc]  # noqa: SLF001


if __name__ == "__main__":
    test_missing_and_malformed_policy_refuse()
    test_red_mutation_deleting_fix_row_makes_fix_refuse()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    raise SystemExit(1 if _failed else 0)
