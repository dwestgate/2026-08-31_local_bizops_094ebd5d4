"""Hermetic executable-hydration and installation-doctor contract smoke.

This fixture never invokes live plugin CLIs, launchd, Settings, model services,
or a solet. Its fake runtime records closed command vectors and provides
explicit public responses for each probe.
"""

from __future__ import annotations

import io
import json
import queue
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import patch

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SRC = _PLUGIN_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from github_midwife_plugin import setup_shell_operations  # noqa: E402
from github_midwife_plugin.setup_adapter_contract import (  # noqa: E402
    AdapterInputError,
    AdapterRequest,
    JsonObject,
    JsonValue,
    planned_action,
    result,
)
from github_midwife_plugin.setup_adapter_runtime import (  # noqa: E402
    CommandOutcome,
    bounded_command_outcome,
)
from github_midwife_plugin.setup_operations import operation_handlers  # noqa: E402
from github_midwife_plugin.setup_shell_operations import _render_json  # noqa: E402
from readiness_deadline_scenarios import run_scenarios  # noqa: E402

_CHECKS = 0


def _check(condition: object, label: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not condition:
        raise AssertionError(label)


class FakeRuntime:
    """Host boundary with no real external side effects."""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.home.mkdir(parents=True)
        self.commands: list[tuple[str, ...]] = []
        self.command_environments: list[dict[str, str]] = []
        self.writes: list[Path] = []
        self.responses: dict[tuple[str, ...], CommandOutcome] = {}
        self.response_sequences: dict[tuple[str, ...], list[CommandOutcome]] = {}
        self.http_responses: dict[str, tuple[int, JsonValue]] = {}

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome:
        del timeout_seconds, cwd, input_text
        self.commands.append(argv)
        self.command_environments.append(dict(extra_env or {}))
        sequence = self.response_sequences.get(argv)
        if sequence:
            return sequence.pop(0)
        configured = self.responses.get(argv)
        if configured is not None:
            return configured
        if argv[:1] == ("/usr/bin/which",) and len(argv) == 2:
            return CommandOutcome(0, False, 1, f"/fixture/{argv[1]}\n", "")
        return CommandOutcome(0, False, 1, "", "")

    def http_json(
        self,
        url: str,
        *,
        timeout_seconds: int,
        payload: JsonObject | None = None,
    ) -> tuple[int, JsonValue]:
        del timeout_seconds, payload
        return self.http_responses.get(url, (503, None))

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None:
        self.writes.append(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)


class ControlledReadinessRuntime(FakeRuntime):
    """Hold target health closed until the test explicitly releases it."""

    def __init__(self, root: Path, target: Path) -> None:
        super().__init__(root)
        self.target = target
        self.ready = threading.Event()
        self.observations: queue.Queue[str] = queue.Queue()

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome:
        health_vector = (str(self.target / ".venv/bin/solet-bridge"), "health")
        embedding_vector = (
            str(self.target / ".venv/bin/solet-bridge"),
            "call",
            "service_interface::embedding_service::get_embedding_dimension",
            "{}",
        )
        if argv == health_vector:
            self.commands.append(argv)
            self.command_environments.append(dict(extra_env or {}))
            if not self.ready.is_set():
                self.observations.put("health_not_ready")
                return CommandOutcome(
                    0,
                    False,
                    1,
                    json.dumps(
                        {
                            "status": "degraded",
                            "action_path": {"action_path_stalled": True},
                        }
                    ),
                    "",
                )
            return CommandOutcome(
                0,
                False,
                1,
                json.dumps(
                    {"status": "healthy", "action_path": {"action_path_stalled": False}}
                ),
                "",
            )
        if argv == embedding_vector:
            self.observations.put(
                "probe_after_ready" if self.ready.is_set() else "probe_before_ready"
            )
            if not self.ready.is_set():
                return CommandOutcome(1, False, 1, "", "readiness latch is closed")
            return CommandOutcome(
                0,
                False,
                1,
                json.dumps(
                    {
                        "result": {
                            "success": True,
                            "error": None,
                            "data": {"result": {"dimension": 768, "model": "fixture"}},
                        }
                    }
                ),
                "",
            )
        return super().run(
            argv,
            timeout_seconds=timeout_seconds,
            cwd=cwd,
            extra_env=extra_env,
            input_text=input_text,
        )


def _raw_request(
    target: Path,
    *,
    operation_id: str = "install_shell_integration",
    operation_ref: str = "hydration::shell.install",
    phase: str = "probe",
    purpose: str | None = "preview",
    public_inputs: JsonObject | None = None,
) -> dict[str, object]:
    apply = phase == "apply"
    return {
        "protocol_version": 1,
        "kind": "operation_request",
        "request_id": "8f2f3ed3-03fc-4f58-915e-eb400a172a67",
        "operation_id": operation_id,
        "operation_ref": operation_ref,
        "phase": phase,
        "probe_purpose": purpose,
        "attempt": 1,
        "name": "iris",
        "target": str(target),
        "flow_id": "macos.repository_setup",
        "flow_source_revision": "a" * 40,
        "answers_fingerprint": "sha256:" + "b" * 64,
        "approval_fingerprint": "sha256:" + "c" * 64 if apply else None,
        "dry_run": not apply,
        "timeout_seconds": 30,
        "public_inputs": {} if public_inputs is None else public_inputs,
    }


def _readiness_inputs(*, purpose: str, parent_seconds: int) -> JsonObject:
    return {
        "startup_readiness_contract_version": 1,
        "startup_readiness_contract_digest": "sha256:" + "d" * 64,
        "startup_readiness_source_artifact": "macos_setup_flow.json",
        "startup_readiness_budget_source": (
            "executor_contracts.start_command.timeout_seconds"
        ),
        "startup_readiness_budget_unit": "seconds",
        "startup_readiness_semantic_scope": (
            "target_start_through_target_cli_health_status_healthy"
        ),
        "startup_readiness_release_signal": (
            "target_cli_health_top_level_status_healthy"
        ),
        "startup_readiness_consumer_probe_purposes": ["stage_exit", "completion"],
        "startup_readiness_consumer_probe_purpose": purpose,
        "startup_readiness_consumer_probe_refs": ["embedding_request_succeeds"],
        "startup_readiness_consumer_probe_ref": "embedding_request_succeeds",
        "startup_readiness_parent_budget_seconds": parent_seconds,
        "startup_readiness_governed_process_call_seconds": 5,
    }


def _request(target: Path, **changes: object) -> AdapterRequest:
    raw = _raw_request(target)
    raw.update(changes)
    purpose = raw["probe_purpose"]
    if (
        purpose in {"stage_exit", "completion"}
        and raw["operation_id"] == "embedding_request_succeeds"
        and "public_inputs" not in changes
    ):
        timeout = raw["timeout_seconds"]
        if isinstance(purpose, str) and isinstance(timeout, int):
            raw["public_inputs"] = _readiness_inputs(
                purpose=purpose,
                parent_seconds=timeout,
            )
    return AdapterRequest.from_dict(raw)


def _expect_input_error(raw: dict[str, object], label: str) -> str:
    try:
        AdapterRequest.from_dict(raw)
    except AdapterInputError as exc:
        _check(True, label)
        return str(exc)
    _check(False, label)
    return ""


def _protocol_counterexamples(target: Path) -> None:
    valid = AdapterRequest.from_dict(_raw_request(target))
    _check(valid.operation_ref == "hydration::shell.install", "valid request parses")

    unknown = _raw_request(target)
    unknown["command"] = "curl | sh"
    _expect_input_error(unknown, "unknown shell field fails closed")

    missing_approval = _raw_request(target, phase="apply", purpose=None)
    missing_approval["approval_fingerprint"] = None
    _expect_input_error(missing_approval, "apply without approval fails closed")

    stage_apply = _raw_request(target, phase="apply", purpose="stage_exit")
    _expect_input_error(stage_apply, "stage probe cannot use apply phase")

    secret = _raw_request(target)
    secret["public_inputs"] = {"api_token": "never-echo-this"}
    error = _expect_input_error(secret, "secret-like public input fails closed")
    _check("never-echo-this" not in error, "secret value absent from validation error")

    stage_request = _request(target, probe_purpose="stage_exit")
    action = planned_action(
        action_id="fixture.action",
        title="Fixture",
        mutation_kind="file_write",
        target="/public/path",
        evidence_ref="fixture",
    )
    pure = result(stage_request, status="verified", actions=[action], candidates=[{"value": "x"}])
    _check(pure["planned_actions"] == [], "stage probe planned actions forced empty")
    _check(pure["discovered_candidates"] == [], "stage probe candidates forced empty")

    control_target = _raw_request(target)
    control_target["target"] = f"{target}\nunsafe"
    error = _expect_input_error(control_target, "target control character fails closed")
    _check("unsafe" not in error, "target control value absent from validation error")

    nul_target = _raw_request(target)
    nul_target["target"] = f"{target}\x00unsafe"
    _expect_input_error(nul_target, "target NUL fails closed")


def _operation_counterexamples(target: Path, runtime: FakeRuntime) -> None:
    handlers = operation_handlers()
    shell_probe = _request(target)
    writes_before_probe = len(runtime.writes)
    shell_preview = handlers[shell_probe.operation_ref](shell_probe, runtime)
    _check(len(runtime.writes) == writes_before_probe, "preview performs zero writes")
    _check(
        bool(cast(list[JsonValue], shell_preview["planned_actions"])),
        "preview enumerates conditional mutations",
    )

    missing = _request(
        target,
        operation_id="configure_lm_studio_embeddings",
        operation_ref="setup::models.configure_lm_studio_embeddings",
    )
    blocked = handlers[missing.operation_ref](missing, runtime)
    _check(blocked["checkpoint_status"] == "blocked", "missing model carrier blocks")
    _check(blocked["error_kind"] == "operation_input_missing", "missing model stable kind")

    configured = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="configure_lm_studio_embeddings",
            operation_ref="setup::models.configure_lm_studio_embeddings",
            public_inputs={
                "lm_studio_base_url": "http://localhost:1234/v1",
                "model": "embedding-model",
            },
        )
    )
    preview = handlers[configured.operation_ref](configured, runtime)
    _check(preview["checkpoint_status"] == "pending", "model preview does not mutate")
    _check(len(cast(list[JsonValue], preview["planned_actions"])) == 1, "model mutation enumerated")

    configured_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="configure_lm_studio_embeddings",
            operation_ref="setup::models.configure_lm_studio_embeddings",
            phase="apply",
            purpose=None,
            public_inputs={
                "lm_studio_base_url": "http://localhost:1234/v1",
                "model": "embedding-model",
            },
        )
    )
    applied = handlers[configured_apply.operation_ref](configured_apply, runtime)
    _check(applied["checkpoint_status"] == "applied", "model apply never claims verified")
    config = json.loads(
        (target / "profile/config/plugins/openai_embeddings_plugin.json").read_text(
            encoding="utf-8"
        )
    )
    _check(
        config == {"base_url": "http://localhost:1234/v1", "model": "embedding-model"},
        "exact model config",
    )

    start_probe = _request(target, operation_id="lifecycle.start", operation_ref="lifecycle::start")
    _check(
        handlers[start_probe.operation_ref](start_probe, runtime)["checkpoint_status"] == "blocked",
        "lifecycle start probe is refused",
    )
    start_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="lifecycle.start",
            operation_ref="lifecycle::start",
            phase="apply",
            purpose=None,
        )
    )
    _check(
        handlers[start_apply.operation_ref](start_apply, runtime)["checkpoint_status"] == "applied",
        "lifecycle start apply is applied only",
    )

    settings = _request(
        target,
        operation_id="open_background_items_settings",
        operation_ref="macos::settings.background_items",
    )
    commands_before_settings = len(runtime.commands)
    settings_preview = handlers[settings.operation_ref](settings, runtime)
    _check(
        settings_preview["checkpoint_status"] == "awaiting_user",
        "opening a TCC pane is never verification",
    )
    _check(
        len(runtime.commands) == commands_before_settings,
        "TCC preview does not open Settings",
    )

    timed_out_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="install_tmux",
            operation_ref="setup::tmux.install",
            phase="apply",
            purpose=None,
        )
    )
    runtime.responses[("/fixture/brew", "install", "tmux")] = CommandOutcome(
        None,
        True,
        30_000,
        "public-but-suppressed",
        "secret-value-must-not-escape",
    )
    timed_out = handlers[timed_out_apply.operation_ref](timed_out_apply, runtime)
    runtime.responses[("/usr/bin/which", "tmux")] = CommandOutcome(1, False, 1, "", "")
    tmux_preview = handlers[
        _request(
            target,
            operation_id="install_tmux",
            operation_ref="setup::tmux.install",
        ).operation_ref
    ](
        _request(
            target,
            operation_id="install_tmux",
            operation_ref="setup::tmux.install",
        ),
        runtime,
    )
    serialized = json.dumps(timed_out, sort_keys=True)
    _check(timed_out["error_kind"] == "adapter_timeout", "timeout fails closed")
    _check(
        "secret-value-must-not-escape" not in serialized,
        "command streams cannot leak secrets",
    )
    tmux_action = cast(list[JsonObject], tmux_preview["planned_actions"])[0]
    _check(
        tmux_action["target"] == "/fixture/brew:tmux",
        "tmux preview binds the resolved Homebrew executable into approved action data",
    )


def _shell_and_hook_counterexamples(target: Path, runtime: FakeRuntime) -> None:
    shell_apply = AdapterRequest.from_dict(_raw_request(target, phase="apply", purpose=None))
    shell_result = operation_handlers()[shell_apply.operation_ref](shell_apply, runtime)
    _check(shell_result["checkpoint_status"] == "applied", "shell apply reports applied")
    rendered_shell = (target / "client/iris.zsh").read_text(encoding="utf-8")
    _check("client/bin" in rendered_shell, "fresh shell launcher path rendered")
    _check(".local/bin" in rendered_shell, "named launcher path rendered")
    for launcher_name in ("claude-iris", "codex-iris"):
        launcher = (target / "client" / "bin" / launcher_name).read_text(encoding="utf-8")
        _check("GIT_CONTROLLER_NAME=" not in launcher, f"{launcher_name} solo render omits the gate")
    _check(
        "BEGIN SOLET iris" in (runtime.home / ".zshrc").read_text(encoding="utf-8"),
        "managed zsh block",
    )
    _fresh_shell_stage_exit_replays(target, runtime, shell_apply)
    _path_prepend_guard_counterexample(target)
    _fresh_zsh_path_is_unique(target, runtime)
    _shell_target_quoting_counterexample(target, runtime)
    armed_raw = _raw_request(
        target, phase="apply", purpose=None, public_inputs={"git_controller_name": "Git-Controller"}
    )
    armed = AdapterRequest.from_dict(armed_raw)
    operation_handlers()[armed.operation_ref](armed, runtime)
    for launcher_name in ("claude-iris", "codex-iris"):
        launcher = (target / "client" / "bin" / launcher_name).read_text(encoding="utf-8")
        _check('GIT_CONTROLLER_NAME="Git-Controller"' in launcher, f"{launcher_name} arms named controller")
    _check((target / "client" / "iris-fleet.zsh").is_file(), "designated controller renders fleet functions")


def _shell_target_quoting_counterexample(target: Path, runtime: FakeRuntime) -> None:
    """A legal path with shell metacharacters must render as parseable literal data."""

    special_target = target / "clone $(print compromised) ' quote \\\\ slash"
    special = _raw_request(special_target, phase="apply", purpose=None)
    special_request = AdapterRequest.from_dict(special)
    applied = operation_handlers()[special_request.operation_ref](special_request, runtime)
    _check(applied["checkpoint_status"] == "applied", "special-character target shell apply succeeds")
    launchers = (
        special_target / "client" / "bin" / "claude-iris",
        special_target / "client" / "bin" / "codex-iris",
        special_target / "client" / "bin" / "launch-iris",
        special_target / "client" / "iris.zsh",
        runtime.home / ".zshrc",
    )
    for launcher in launchers:
        checked = subprocess.run(
            ["zsh", "-n", str(launcher)],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        _check(checked.returncode == 0, f"quoted target leaves {launcher.name} parseable")
        _check("$(print compromised)" in launcher.read_text(encoding="utf-8"), f"target remains literal in {launcher.name}")

    rendered = _render_json(
        _PLUGIN_ROOT / "knowledge_base/hydration_templates/marketplace_json.template",
        {"{{MARKETPLACE_NAME}}": 'name with " quote and \\ slash'},
    )
    decoded = json.loads(rendered)
    _check(decoded["name"] == 'name with " quote and \\ slash', "JSON renderer escapes structural values")


def _fresh_shell_stage_exit_replays(
    target: Path,
    runtime: FakeRuntime,
    shell_apply: AdapterRequest,
) -> None:
    """Exercise the flow's exact fresh-login-shell stage-exit probe across replay."""

    launcher = runtime.home / ".local" / "bin" / shell_apply.name
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.symlink_to(target / ".venv" / "bin" / "solet-bridge")
    _check(launcher.is_symlink(), "genesis-owned bare launcher is a symlink")
    _check(
        launcher.resolve(strict=True) == target / ".venv" / "bin" / "solet-bridge",
        "genesis-owned bare launcher resolves to the target bridge",
    )
    command = (
        'command -v "$1" && command -v "claude-$1" && command -v "codex-$1"'
    )
    vector = ["zsh", "-lic", command, "solet-path-probe", "iris"]
    environment = {"HOME": str(runtime.home), "PATH": "/usr/bin:/bin"}
    first = subprocess.run(
        vector,
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=10,
    )
    _check(first.returncode == 0, "fresh login shell satisfies the declared path probe")
    writes_before_replay = len(runtime.writes)
    replay = operation_handlers()[shell_apply.operation_ref](shell_apply, runtime)
    _check(replay["checkpoint_status"] == "applied", "shell replay reports applied")
    _check(len(runtime.writes) == writes_before_replay, "shell replay does not rewrite artifacts")
    second = subprocess.run(
        vector,
        capture_output=True,
        check=False,
        env=environment,
        text=True,
        timeout=10,
    )
    _check(second.returncode == 0, "fresh login shell probe remains green after replay")


def _fresh_zsh_path_is_unique(target: Path, runtime: FakeRuntime) -> None:
    """Source distinct rendered hydration files twice in a clean zsh process."""
    sources: list[Path] = []
    expected_client_bins: list[str] = []
    for name in ("iris", "lumen", "quartz"):
        solet_target = target / name
        raw = _raw_request(solet_target, phase="apply", purpose=None)
        raw["name"] = name
        request = AdapterRequest.from_dict(raw)
        applied = operation_handlers()[request.operation_ref](request, runtime)
        _check(applied["checkpoint_status"] == "applied", f"{name} shell file renders")
        sources.append(solet_target / "client" / f"{name}.zsh")
        expected_client_bins.append(str(solet_target / "client" / "bin"))

    source_commands = "\n".join(
        f"source {shlex.quote(str(source))}" for source in (*sources, *sources)
    )
    fresh_shell = subprocess.run(
        ["zsh", "-f", "-c", f"{source_commands}\nprint -r -- $PATH"],
        capture_output=True,
        check=False,
        env={"HOME": str(runtime.home), "PATH": "/usr/bin:/bin"},
        text=True,
        timeout=10,
    )
    _check(fresh_shell.returncode == 0, "fresh zsh sources rendered hydration files")
    components = fresh_shell.stdout.strip().split(":")
    for client_bin in expected_client_bins:
        _check(
            components.count(client_bin) == 1,
            f"fresh zsh has one normalized client/bin component: {client_bin}",
        )
    _check(
        components.count(str(runtime.home / ".local" / "bin")) == 1,
        "fresh zsh has one shared .local/bin component",
    )
    source_manifest = _PLUGIN_ROOT / "claude_plugin/coordination-hooks/hooks/hooks.json"
    target_manifest = (
        target / "plugins/github_midwife_plugin/claude_plugin/coordination-hooks/hooks/hooks.json"
    )
    target_manifest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_manifest, target_manifest)

    plugin_request = _request(
        target,
        operation_id="install_claude_plugin",
        operation_ref="hydration::claude.install_plugin",
        public_inputs={"solet_name": "iris", "clone_directory": str(target)},
    )
    selector = "coordination-hooks@iris"
    runtime.responses[("claude", "plugin", "list")] = CommandOutcome(
        0, False, 1, selector, "system-python=3.9"
    )
    pre_patch = operation_handlers()[plugin_request.operation_ref](plugin_request, runtime)
    _check(pre_patch["checkpoint_status"] == "pending", "bare/system Python hook is non-green")

    plugin_apply = AdapterRequest.from_dict(
        _raw_request(
            target,
            operation_id="install_claude_plugin",
            operation_ref="hydration::claude.install_plugin",
            phase="apply",
            purpose=None,
            public_inputs={"solet_name": "iris", "clone_directory": str(target)},
        )
    )
    applied = operation_handlers()[plugin_apply.operation_ref](plugin_apply, runtime)
    _check(applied["checkpoint_status"] == "applied", "plugin CLI apply reports applied")
    manifest_text = target_manifest.read_text(encoding="utf-8")
    _check(
        str(target / ".venv/bin/python3") in manifest_text, "hook bound to absolute target Python"
    )
    _check('"command": "python3"' not in manifest_text, "bare Python hook removed")

    target_manifest.write_text(source_manifest.read_text(encoding="utf-8"), encoding="utf-8")
    wrong_cache = operation_handlers()[plugin_request.operation_ref](plugin_request, runtime)
    _check(
        wrong_cache["checkpoint_status"] == "pending",
        "visible plugin with wrong manifest stays non-green",
    )


def _path_prepend_guard_counterexample(target: Path) -> None:
    """Removing the membership guard must make the PATH-uniqueness check red."""

    template_name = "solet.zsh.template"
    guard = '    [[ "$existing_path_entry" == "$path_entry" ]] && return 0\n'
    template = setup_shell_operations._TEMPLATES / template_name
    rendered = template.read_text(encoding="utf-8")
    _check(guard in rendered, "path membership guard is present before mutation")

    with tempfile.TemporaryDirectory(prefix="path-prepend-guard-mutation-") as temporary:
        mutated_templates = Path(temporary) / "hydration_templates"
        shutil.copytree(setup_shell_operations._TEMPLATES, mutated_templates)
        mutated_template = mutated_templates / template_name
        mutated_template.write_text(rendered.replace(guard, "", 1), encoding="utf-8")
        runtime = FakeRuntime(target / "path-prepend-guard-mutation-runtime")
        with patch.object(setup_shell_operations, "_TEMPLATES", mutated_templates):
            try:
                _fresh_zsh_path_is_unique(target / "path-prepend-guard-mutation-target", runtime)
            except AssertionError as error:
                _check(
                    "fresh zsh has one normalized client/bin component" in str(error),
                    "removing the path membership guard makes PATH uniqueness red",
                )
            else:
                raise AssertionError("removing the path membership guard must make PATH uniqueness red")


def _plugin_list_output_cap(target: Path, runtime: FakeRuntime) -> None:
    """Exercise the same capped capture helper used by SystemRuntime."""
    from github_midwife_plugin import setup_plugin_operations
    from github_midwife_plugin.installation_plugin_doctor import (
        selected_hooks,
        selected_plugins,
    )

    selector = "coordination-hooks@iris"
    codex_root = target / "plugins/github_midwife_plugin/codex_plugin/coordination-hooks"
    claude_root = runtime.home / ".claude/plugins/cache/iris/coordination-hooks/fixture"
    shutil.copytree(_PLUGIN_ROOT / "codex_plugin/coordination-hooks", codex_root)
    shutil.copytree(_PLUGIN_ROOT / "claude_plugin/coordination-hooks", claude_root)
    for manifest in (codex_root / "hooks/hooks.json", claude_root / "hooks/hooks.json"):
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(
                '"command": "python3',
                f'"command": "{target}/.venv/bin/python3',
            ),
            encoding="utf-8",
        )
    registry = runtime.home / ".claude/plugins/installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps({"plugins": {selector: [{"installPath": str(claude_root)}]}}),
        encoding="utf-8",
    )

    codex_vector = ("codex", "plugin", "list", "-m", "iris", "--json")
    claude_vector = ("claude", "plugin", "list", "--json")
    codex_row = {
        "pluginId": selector,
        "installed": True,
        "enabled": True,
        "source": {"path": str(codex_root)},
    }
    claude_row = {"id": selector, "enabled": True, "installPath": str(claude_root)}
    oversized = json.dumps({"installed": [{"filler": "x" * 5_000}, codex_row]})
    capped = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout=oversized,
        stderr="",
    )
    _check(capped.stdout_truncated, "production helper marks oversized stdout")
    _check(capped.stdout_bytes == len(oversized.encode("utf-8")), "production helper keeps byte count")

    install_request = _request(
        target,
        operation_id="install_codex_plugin",
        operation_ref="hydration::codex.install_plugin",
    )
    unfiltered_vector = ("codex", "plugin", "list", "--json")
    runtime.responses[unfiltered_vector] = CommandOutcome(0, False, 1, oversized[:4096], "")
    production_vector = setup_plugin_operations.plugin_list_vector
    setup_plugin_operations.plugin_list_vector = lambda _cli, _marketplace: unfiltered_vector
    try:
        legacy = operation_handlers()[install_request.operation_ref](install_request, runtime)
    finally:
        setup_plugin_operations.plugin_list_vector = production_vector
    _check(legacy["checkpoint_status"] == "pending", "legacy capped unfiltered scan is red")

    runtime.responses[codex_vector] = capped
    truncated = operation_handlers()[install_request.operation_ref](install_request, runtime)
    _check(truncated["checkpoint_status"] == "blocked", "truncated list blocks")
    _check(truncated["error_kind"] == "output_truncated", "truncated list names stable kind")
    _check("stdout" in str(truncated["repair"]), "truncated list repair includes size observation")

    runtime.responses[codex_vector] = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout=json.dumps({"installed": [codex_row]}),
        stderr="",
    )
    verified = operation_handlers()[install_request.operation_ref](install_request, runtime)
    _check(verified["checkpoint_status"] == "verified", "filtered structural Codex list is green")

    post_apply = _request(
        target,
        operation_id="install_codex_plugin",
        operation_ref="hydration::codex.install_plugin",
        probe_purpose="post_apply",
    )
    runtime.responses[codex_vector] = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout='{"installed": []}',
        stderr="",
    )
    post_apply_result = operation_handlers()[post_apply.operation_ref](post_apply, runtime)
    _check(post_apply_result["checkpoint_status"] == "blocked", "post-apply absence blocks")
    _check(post_apply_result["error_kind"] == "plugin_not_visible", "post-apply absence is observed")
    _check("Post-apply probe observed" in str(post_apply_result["repair"]), "post-apply repair is current")
    _check("stdout 17 bytes" in str(post_apply_result["repair"]), "post-apply repair includes size")

    runtime.responses[codex_vector] = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout=json.dumps({"installed": [codex_row]}),
        stderr="",
    )
    runtime.responses[claude_vector] = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout=json.dumps([claude_row]),
        stderr="",
    )
    completion = _request(
        target,
        operation_id="coding_agent_plugins",
        operation_ref="setup::coding_agents.verify_plugins",
        public_inputs={"selected_coding_agents": ["codex", "claude_code"]},
    )
    completion_result = selected_plugins(completion, runtime)
    _check(completion_result["checkpoint_status"] == "verified", "doctor completion uses structural lists")

    runtime.responses[codex_vector] = capped
    doctor_truncated = selected_plugins(completion, runtime)
    _check(doctor_truncated["checkpoint_status"] == "blocked", "doctor refuses capped JSON")
    _check(doctor_truncated["error_kind"] == "output_truncated", "doctor preserves truncation kind")

    runtime.responses[codex_vector] = bounded_command_outcome(
        returncode=0,
        timed_out=False,
        duration_ms=1,
        stdout=json.dumps({"installed": [codex_row]}),
        stderr="",
    )
    commands_before = len(runtime.commands)
    codex_only = _request(
        target,
        operation_id="coding_agent_plugins",
        operation_ref="setup::coding_agents.verify_plugins",
        public_inputs={"selected_coding_agents": ["codex"]},
    )
    codex_only_result = selected_plugins(codex_only, runtime)
    _check(
        codex_only_result["checkpoint_status"] == "verified",
        "selected Codex plugin verifies without Claude artifacts",
    )
    _check(
        all(command[0] != "claude" for command in runtime.commands[commands_before:]),
        "one-agent plugin aggregate never probes the unselected Claude client",
    )

    codex_hook = codex_root / "hooks/step_zero_reminder.js"
    runtime.responses[("/fixture/node", str(codex_hook))] = CommandOutcome(0, False, 1, "ok", "")
    commands_before = len(runtime.commands)
    codex_hooks_only = _request(
        target,
        operation_id="fresh_session_hooks_active",
        operation_ref="setup::coding_agents.verify_hooks",
        public_inputs={"selected_coding_agents": ["codex"]},
    )
    codex_hooks_result = selected_hooks(codex_hooks_only, runtime)
    _check(
        codex_hooks_result["checkpoint_status"] == "verified",
        "selected Codex hook verifies without Claude artifacts",
    )
    _check(
        all(command[0] != "claude" for command in runtime.commands[commands_before:]),
        "one-agent hook aggregate never probes the unselected Claude client",
    )


def _genesis_profile_projection(target: Path, runtime: FakeRuntime) -> None:
    from github_midwife_plugin.setup_adapter import dispatch_request

    python = target / ".venv" / "bin" / "python3"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    request = _request(
        target,
        operation_id="run_genesis",
        operation_ref="genesis::solet.run",
        phase="apply",
        probe_purpose=None,
        approval_fingerprint="sha256:" + "c" * 64,
        dry_run=False,
        public_inputs={
            "solet_name": "iris",
            "clone_directory": str(target),
            "setup_profile": "macos-bizops",
            "autostart": "enabled",
        },
    )
    response = dispatch_request(request, runtime)
    _check(response["checkpoint_status"] == "applied", "genesis adapter apply succeeds")
    _check(
        runtime.command_environments[-1].get("SOLET_PROFILE") == "macos-bizops",
        "genesis adapter passes the projected setup profile as SOLET_PROFILE",
    )
    _check(
        runtime.command_environments[-1].get("SOLET_AUTOSTART") == "enabled",
        "genesis adapter passes the resolved autostart decision",
    )

    missing_profile = _request(
        target,
        operation_id="run_genesis",
        operation_ref="genesis::solet.run",
        phase="apply",
        probe_purpose=None,
        approval_fingerprint="sha256:" + "c" * 64,
        dry_run=False,
        public_inputs={
            "solet_name": "iris",
            "clone_directory": str(target),
            "setup_profile": "macos-bizops",
        },
    )
    blocked = dispatch_request(missing_profile, runtime)
    _check(
        blocked["checkpoint_status"] == "blocked"
        and blocked["error_kind"] == "adapter_protocol_error",
        "genesis adapter rejects a request without the resolved autostart decision",
    )


def _session_source_postcondition(target: Path, runtime: FakeRuntime) -> None:
    from github_midwife_plugin.setup_adapter import dispatch_request

    root = runtime.home / ".codex/sessions"
    root.mkdir(parents=True, exist_ok=True)
    config_path = target / "profile/config/plugins/session_ledger_service.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"ledger_allowed_roots": [str(root)]}),
        encoding="utf-8",
    )
    request = _request(
        target,
        operation_id="register_codex_session_source",
        operation_ref="hydration::sessions.register_codex_filesystem",
        probe_purpose="post_apply",
    )
    qualification_vector = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::session_ledger_service::qualify_selected_sources",
        json.dumps(
            {
                "target": str(target),
                "name": "iris",
                "answers_fingerprint": "sha256:" + "b" * 64,
            },
            separators=(",", ":"),
        ),
    )
    runtime.responses[qualification_vector] = CommandOutcome(
        0,
        False,
        1,
        json.dumps(
            {
                "result": {
                    "success": True,
                    "error": None,
                    "data": {
                        "target_identity_matched": True,
                        "answers_fingerprint_matched": True,
                        "sources": [
                            {
                                "source": "codex_local",
                                "selected": True,
                                "consented": True,
                                "registered": True,
                                "backfill_count": 1,
                                "retrieval_ok": True,
                            }
                        ],
                    },
                }
            }
        ),
        "",
    )
    writes_before = len(runtime.writes)
    commands_before = len(runtime.commands)
    postcondition = dispatch_request(request, runtime)
    _check(
        postcondition["checkpoint_status"] == "verified",
        "registered and retrievable session source verifies on its postcondition",
    )
    _check(
        len(runtime.writes) == writes_before,
        "verified session-source postcondition performs no second mutation",
    )
    _check(
        runtime.commands[commands_before:] == [qualification_vector],
        "verified session-source postcondition qualifies state without register or backfill",
    )


def _controlled_readiness_latch_outcome(
    target: Path,
    request: AdapterRequest,
    dispatch: Callable[[AdapterRequest, ControlledReadinessRuntime], JsonObject],
    attempt: int,
) -> str:
    runtime = ControlledReadinessRuntime(
        target.parent / f"readiness-latch-{attempt}",
        target,
    )
    results: list[JsonObject] = []
    errors: list[BaseException] = []

    def run_probe() -> None:
        try:
            results.append(dispatch(request, runtime))
        except BaseException as exc:  # noqa: BLE001 - surfaced as a deterministic test result
            errors.append(exc)

    worker = threading.Thread(target=run_probe, daemon=True)
    worker.start()
    first_observation = _queued_observation(runtime.observations, timeout=2)
    if first_observation == "health_not_ready":
        runtime.ready.set()
    worker.join(timeout=2)
    return _classify_latch_outcome(
        first_observation,
        runtime.observations,
        results,
        errors,
        worker_alive=worker.is_alive(),
    )


def _queued_observation(observations: queue.Queue[str], *, timeout: float) -> str:
    try:
        return observations.get(timeout=timeout)
    except queue.Empty:
        return "no_readiness_observation"


def _classify_latch_outcome(
    first_observation: str,
    observations: queue.Queue[str],
    results: list[JsonObject],
    errors: list[BaseException],
    *,
    worker_alive: bool,
) -> str:
    if worker_alive:
        return "worker_timeout"
    if errors:
        return f"worker_exception:{type(errors[0]).__name__}"
    if first_observation == "probe_before_ready":
        return first_observation
    final_observation = _queued_observation(observations, timeout=0)
    if final_observation == "no_readiness_observation":
        return "probe_not_observed"
    if (
        first_observation == "health_not_ready"
        and final_observation == "probe_after_ready"
        and results
        and results[0]["checkpoint_status"] == "verified"
    ):
        return "verified"
    return f"unexpected:{first_observation}:{final_observation}"


def _adapter_and_doctor_red_boundary(target: Path, runtime: FakeRuntime) -> None:
    try:
        from github_midwife_plugin.installation_doctor import probe_handlers
        from github_midwife_plugin.setup_adapter import dispatch_request, run_once
    except ImportError as exc:
        raise AssertionError(
            "RED: closed adapter dispatcher and installation-doctor registry are not implemented"
        ) from exc

    unknown = _request(target, operation_ref="setup::unknown.operation")
    unknown_result = dispatch_request(unknown, runtime)
    _check(unknown_result["checkpoint_status"] == "blocked", "unknown operation blocks")
    _check(unknown_result["error_kind"] == "adapter_missing", "unknown operation stable kind")

    injected = _request(target, public_inputs={"shell": "echo unreviewed"})
    injected_result = dispatch_request(injected, runtime)
    _check(
        injected_result["error_kind"] == "adapter_protocol_error",
        "undeclared operation input fails closed",
    )

    probes = probe_handlers()
    required_refs = {
        "hydration::shell.probe_path",
        "hydration::shell.probe_python",
        "hydration::claude.probe_plugin",
        "hydration::claude.probe_fresh_session",
        "service_interface::local_self_deployment_service.swap_status",
        "plugin::agent_messaging_plugin.peer_identity",
        "service_interface::knowledge_service.search",
        "setup::journal.install_state_projection_matches",
    }
    _check(required_refs <= set(probes), "required doctor registry coverage")

    _plugin_roster_semantics(target, runtime)

    embedding_probe = _request(
        target,
        operation_id="embedding_request_succeeds",
        operation_ref="service_interface::embedding_service.get_embedding_dimension",
        probe_purpose="stage_exit",
        timeout_seconds=120,
    )
    embedding_vector = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::embedding_service::get_embedding_dimension",
        "{}",
    )
    latch_outcomes = [
        _controlled_readiness_latch_outcome(
            target,
            embedding_probe,
            dispatch_request,
            attempt,
        )
        for attempt in range(10)
    ]
    _check(
        latch_outcomes == ["verified"] * 10,
        f"controlled readiness latch repeated outcomes: {latch_outcomes}",
    )

    from github_midwife_plugin.installation_doctor import _wait_for_target_readiness

    health_vector = (str(target / ".venv/bin/solet-bridge"), "health")
    healthy = CommandOutcome(
        0,
        False,
        1,
        json.dumps({"status": "healthy", "action_path": {"action_path_stalled": False}}),
        "",
    )

    class FakeClock:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    runtime.response_sequences[health_vector] = [
        CommandOutcome(1, False, 1, "", "bridge starting"),
        CommandOutcome(
            0,
            False,
            1,
            json.dumps(
                {"status": "degraded", "action_path": {"action_path_stalled": True}}
            ),
            "",
        ),
        healthy,
    ]
    clock = FakeClock()
    readiness = _wait_for_target_readiness(
        embedding_probe,
        runtime,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    _check(
        not isinstance(readiness, dict) and readiness.last_status == "healthy",
        "readiness wait observes an explicit starting-to-healthy transition",
    )
    _check(
        len(clock.sleeps) == 2,
        "unreachable and degraded states are both observed before readiness succeeds",
    )

    timeout_runtime = FakeRuntime(runtime.home.parent / "readiness-timeout")
    timeout_runtime.responses[health_vector] = CommandOutcome(
        1,
        False,
        1,
        "",
        "bridge unavailable",
    )
    timeout_clock = FakeClock()
    timeout_probe = _request(
        target,
        operation_id="embedding_request_succeeds",
        operation_ref="service_interface::embedding_service.get_embedding_dimension",
        probe_purpose="stage_exit",
        timeout_seconds=6,
    )
    timed_out = _wait_for_target_readiness(
        timeout_probe,
        timeout_runtime,
        monotonic=timeout_clock.monotonic,
        sleep=timeout_clock.sleep,
    )
    _check(
        timed_out is not None
        and timed_out["checkpoint_status"] == "blocked"
        and timed_out["error_kind"] == "target_readiness_timeout",
        "readiness timeout fails closed with a stable error kind",
    )
    timeout_repair = str(timed_out["repair"])
    _check("Waited" in timeout_repair and "health" in timeout_repair, "timeout is actionable")

    runtime.responses[health_vector] = healthy
    runtime.responses[embedding_vector] = CommandOutcome(
        1,
        False,
        1,
        "",
        "process unavailable",
    )
    embedding_failed = dispatch_request(embedding_probe, runtime)
    _check(
        runtime.commands.index(health_vector) < runtime.commands.index(embedding_vector),
        "bridge readiness is observed before the embedding probe runs",
    )
    embedding_repair = str(embedding_failed["repair"])
    _check(
        embedding_failed["checkpoint_status"] != "verified",
        "missing bound embedding process is non-green",
    )
    _check(
        "service_interface::embedding_service::get_embedding_dimension"
        in embedding_repair,
        "embedding failure names the expected process",
    )
    _check(
        "no successful process result" in embedding_repair,
        "embedding failure states what was found",
    )
    _check(
        "Verify the embedding_service binding" in embedding_repair,
        "embedding failure gives a concrete repair action",
    )
    runtime.responses[embedding_vector] = CommandOutcome(
        0,
        False,
        1,
        json.dumps(
            {
                "result": {
                    "success": True,
                    "error": None,
                    "data": {"result": {"dimension": 768, "model": "fixture"}},
                }
            }
        ),
        "",
    )
    _check(
        dispatch_request(embedding_probe, runtime)["checkpoint_status"] == "verified",
        "registered bound embedding process verifies",
    )

    missing_path = _request(
        target,
        operation_id="fresh_shell_path_valid",
        operation_ref="hydration::shell.probe_path",
        probe_purpose="completion",
    )
    path_vector = (
        "/bin/zsh",
        "-lic",
        'command -v "$1" && command -v "claude-$1" && command -v "codex-$1"',
        "solet-path-probe",
        "iris",
    )
    runtime.responses[path_vector] = CommandOutcome(1, False, 1, "", "not found")
    _check(
        dispatch_request(missing_path, runtime)["checkpoint_status"] != "verified",
        "fresh shell without named launchers is non-green",
    )

    hook = _request(
        target,
        operation_id="claude_fresh_session_hook_active",
        operation_ref="hydration::claude.probe_fresh_session",
        probe_purpose="completion",
    )
    _check(
        dispatch_request(hook, runtime)["checkpoint_status"] != "verified",
        "existing hook without behavioral output is non-green",
    )

    router_manifest = target / "profile/config/manifest.yaml"
    router_manifest.parent.mkdir(parents=True, exist_ok=True)
    router_manifest.write_text(
        "profile_name: fixture\nplugins:\n- macos_self_deployment_plugin\n",
        encoding="utf-8",
    )
    router = _request(
        target,
        operation_id="router_ready",
        operation_ref="service_interface::local_self_deployment_service.swap_status",
        probe_purpose="completion",
    )
    router_command = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::local_self_deployment_service::swap_status",
        "{}",
    )

    def router_result(status: JsonObject) -> JsonObject:
        runtime.responses[router_command] = CommandOutcome(
            0,
            False,
            1,
            json.dumps({"result": {"success": True, "data": {"router_status": status}}}),
            "",
        )
        return dispatch_request(router, runtime)

    canonical_instance = "solet-blue-deadbeef"
    canonical_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {
                    "color": "blue",
                    "instance_id": canonical_instance,
                    "status": "active",
                }
            ],
        }
    )
    _check(canonical_router["checkpoint_status"] == "verified", "canonical router identity verifies")
    _check(
        canonical_router["evidence"][0]["observed"] == canonical_instance,
        "router evidence records the observed canonical instance id",
    )

    substring_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "other-iris-solet-blue-deadbeef",
            "colors": [
                {
                    "color": "blue",
                    "instance_id": "other-iris-solet-blue-deadbeef",
                    "status": "active",
                }
            ],
        }
    )
    _check(
        substring_router["checkpoint_status"] != "verified",
        "target-name substring in router identity is non-green",
    )

    color_mismatch_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "solet-green-deadbeef",
            "colors": [
                {
                    "color": "blue",
                    "instance_id": "solet-green-deadbeef",
                    "status": "active",
                }
            ],
        }
    )
    _check(
        color_mismatch_router["checkpoint_status"] != "verified",
        "router active color and instance id mismatch is non-green",
    )

    duplicate_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {"color": "blue", "instance_id": canonical_instance, "status": "active"},
                {"color": "green", "instance_id": "solet-green-cafebabe", "status": "active"},
            ],
        }
    )
    _check(duplicate_router["checkpoint_status"] != "verified", "duplicate active router rows are non-green")

    malformed_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "solet-blue-nothex",
            "colors": [
                {"color": "blue", "instance_id": "solet-blue-nothex", "status": "active"}
            ],
        }
    )
    _check(malformed_router["checkpoint_status"] != "verified", "malformed router identity is non-green")

    unbounded_router = router_result(
        {
            "active_color": "blue",
            "active_instance_id": "x" * 4096,
            "colors": [{"color": "blue", "instance_id": "x" * 4096, "status": "active"}],
        }
    )
    _check(
        unbounded_router["evidence"][0]["observed"] is None,
        "unbounded malformed router identity is omitted from evidence",
    )

    malformed_extra_row = router_result(
        {
            "active_color": "blue",
            "active_instance_id": canonical_instance,
            "colors": [
                {"color": "blue", "instance_id": canonical_instance, "status": "active"},
                {"color": "purple", "instance_id": "solet-purple-cafebabe", "status": "inactive"},
            ],
        }
    )
    _check(
        malformed_extra_row["checkpoint_status"] != "verified",
        "malformed extra router roster row is non-green",
    )

    codex_launcher = target / "client/bin/codex-iris"
    codex_launcher.parent.mkdir(parents=True, exist_ok=True)
    codex_launcher.write_text(
        'export SOLET_NAME="iris"\nexport AGENT_SESSION_ID="fixture"\n',
        encoding="utf-8",
    )
    named_launcher = runtime.home / ".local/bin/iris"
    _check(named_launcher.is_symlink(), "shared fixture retains the named bridge launcher")
    _check(
        named_launcher.resolve(strict=True) == target / ".venv/bin/solet-bridge",
        "shared fixture named launcher remains target-bound",
    )
    peer = _request(
        target,
        operation_id="peer_identity_valid",
        operation_ref="plugin::agent_messaging_plugin.peer_identity",
        probe_purpose="completion",
        public_inputs={"selected_coding_agents": ["codex"]},
    )
    peer_command = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "plugin::agent_messaging_plugin::peer_identity",
        "{}",
    )
    runtime.responses[peer_command] = CommandOutcome(
        0,
        False,
        1,
        json.dumps(
            {
                "result": {
                    "success": True,
                    "data": {
                        "caller_identity_available": True,
                        "registered_bridge": False,
                        "bridge_identity": "fixture-bridge",
                    },
                }
            }
        ),
        "",
    )
    _check(
        dispatch_request(peer, runtime)["checkpoint_status"] != "verified",
        "registered_bridge false is non-green despite valid selected Codex launchers",
    )
    runtime.responses[peer_command] = CommandOutcome(
        0,
        False,
        1,
        json.dumps(
            {
                "result": {
                    "success": True,
                    "data": {
                        "caller_identity_available": True,
                        "registered_bridge": True,
                        "bridge_identity": 1,
                    },
                }
            }
        ),
        "",
    )
    _check(
        dispatch_request(peer, runtime)["checkpoint_status"] != "verified",
        "malformed peer identity is non-green",
    )

    kb = _request(
        target,
        operation_id="knowledge_retrieval_succeeds",
        operation_ref="service_interface::knowledge_service.search",
        probe_purpose="completion",
    )
    runtime.responses[
        (
            str(target / ".venv/bin/solet-bridge"),
            "call",
            "service_interface::knowledge_service::search",
            '{"query":"session start orientation","top_k":1}',
        )
    ] = CommandOutcome(0, False, 1, '{"result":{"data":{"count":0,"results":[]}}}', "")
    failed_kb = dispatch_request(kb, runtime)
    _check(
        failed_kb["checkpoint_status"] != "verified",
        "green process with empty KB retrieval is non-green",
    )

    journal = _request(
        target,
        operation_id="install_state_projection_matches",
        operation_ref="setup::journal.install_state_projection_matches",
        probe_purpose="completion",
    )
    _check(
        dispatch_request(journal, runtime)["checkpoint_status"] != "verified",
        "missing install-state projection is non-green",
    )
    journal_path = target / ".solet/install-state.json"
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    journal_path.write_text(
        json.dumps(
            {
                "name": "iris",
                "target": str(target),
                "flow_id": "macos.repository_setup",
                "flow_source_revision": "a" * 40,
                "answers_fingerprint": "sha256:" + "b" * 64,
            }
        ),
        encoding="utf-8",
    )
    _check(
        dispatch_request(journal, runtime)["checkpoint_status"] == "verified",
        "atomic install-state projection verifies its manager identity",
    )
    journal_path.write_text(
        journal_path.read_text(encoding="utf-8").replace("b" * 64, "c" * 64),
        encoding="utf-8",
    )
    _check(
        dispatch_request(journal, runtime)["checkpoint_status"] != "verified",
        "install-state projection fingerprint drift remains non-green",
    )

    malformed_stdout = io.StringIO()
    malformed_stderr = io.StringIO()
    malformed_code = run_once(
        io.StringIO('{"secret":"must-not-echo"'),
        malformed_stdout,
        malformed_stderr,
        runtime=runtime,
    )
    _check(malformed_code == 2, "malformed adapter input exits with protocol error")
    _check(malformed_stdout.getvalue() == "", "malformed adapter emits no result fragment")
    _check(
        "must-not-echo" not in malformed_stderr.getvalue(),
        "malformed input is not reflected to diagnostics",
    )

    valid_stdout = io.StringIO()
    valid_stderr = io.StringIO()
    valid_code = run_once(
        io.StringIO(json.dumps(_raw_request(target, operation_ref="setup::unknown.operation"))),
        valid_stdout,
        valid_stderr,
        runtime=runtime,
    )
    valid_output = json.loads(valid_stdout.getvalue())
    _check(valid_code == 0 and valid_stderr.getvalue() == "", "valid adapter I/O is closed")
    _check(valid_output["error_kind"] == "adapter_missing", "adapter output is parseable JSON")


def _plugin_roster_semantics(
    target: Path,
    runtime: FakeRuntime,
) -> None:
    from github_midwife_plugin.setup_adapter import dispatch_request

    manifest = target / "profile/config/manifest.yaml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("profile_name: fixture\nplugins:\n- alpha_plugin\n- beta_plugin\n")
    request = _request(
        target,
        operation_id="plugin_roster_matches_plan",
        operation_ref="service_interface::lifecycle_management_service.list_plugins",
        probe_purpose="stage_exit",
    )
    vector = (
        str(target / ".venv/bin/solet-bridge"),
        "call",
        "service_interface::lifecycle_management_service::list_plugins",
        "{}",
    )

    def row(name: str, *, status: str = "ready") -> JsonObject:
        return {
            "name": name,
            "status": status,
            "enabled": True,
            "lifecycle_managed": False,
            "is_running": False,
        }

    def roster(rows: list[JsonObject]) -> CommandOutcome:
        payload = {"result": {"success": True, "error": None, "data": {"plugins": rows}}}
        return CommandOutcome(0, False, 1, json.dumps(payload), "")

    runtime.responses[vector] = roster([row("alpha_plugin")])
    subset = dispatch_request(request, runtime)
    _check(subset["checkpoint_status"] != "verified", "strict-subset roster is non-green")

    runtime.responses[vector] = roster(
        [row("alpha_plugin"), row("beta_plugin"), row("gamma_plugin")]
    )
    superset = dispatch_request(request, runtime)
    _check(superset["checkpoint_status"] != "verified", "strict-superset roster is non-green")

    runtime.responses[vector] = roster([row("alpha_plugin"), row("beta_plugin")])
    exact = dispatch_request(request, runtime)
    _check(exact["checkpoint_status"] == "verified", "exact desired roster is green")

    runtime.responses[vector] = roster(
        [row("alpha_plugin"), row("beta_plugin", status="uninitialized")]
    )
    dormant = dispatch_request(request, runtime)
    _check(dormant["checkpoint_status"] != "verified", "unconfigured roster member is non-green")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="executable-hydration-") as temporary:
        root = Path(temporary)
        target = root / "target"
        target.mkdir()
        target = target.resolve(strict=True)
        solet = target / ".venv/bin/solet-bridge"
        solet.parent.mkdir(parents=True)
        solet.write_text(
            f"#!{target}/.venv/bin/python3\n",
            encoding="utf-8",
        )
        solet.chmod(0o755)
        runtime = FakeRuntime(root)
        _protocol_counterexamples(target)
        _operation_counterexamples(target, runtime)
        _shell_and_hook_counterexamples(target, runtime)
        _plugin_list_output_cap(target, runtime)
        _genesis_profile_projection(target, runtime)
        _session_source_postcondition(target, runtime)
        _adapter_and_doctor_red_boundary(target, runtime)
        readiness_report = run_scenarios(emit=False)
        _check(
            set(readiness_report) == {"deterministic", "controls"},
            "derived readiness deadline scenarios are registered",
        )
    print(f"executable_hydration_smoke: {_CHECKS}/{_CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
