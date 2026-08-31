"""SEED — install the per-solet command launcher at birth.

A genesis spine phase that puts a ``<name>`` command on the operator's PATH,
pointing at the newborn's own ``solet-bridge`` console script. This is the
no-MCP-first primary interface: after birth, ``<name> search ...`` and
``<name> call ...`` drive the solet over its localhost bridge with NO
MCP required.

Bare symlink by design: the ``solet-bridge`` CLI derives its identity from its OWN
install location (``local_cli.client.resolve_solet_name`` walks to the
clone root), so a symlink from anywhere on PATH resolves into THIS newborn's
venv and pins THIS newborn — reaching no sibling. UNCONDITIONAL (every profile
ships ``agent_messaging_plugin``, so every newborn has the console script).
The same phase appends the newborn's Codex-native MCP bridge table. A correct
existing symlink is a no-op; a stale/wrong symlink is repointed; a NON-symlink
already at the path is a fail-loud refusal. An existing same-name MCP table is
also a fail-loud refusal: it may contain an operator hand-edit and is never
overwritten.

Ensuring ``bin_dir`` is ON the operator's PATH is the hydration shell step's job,
not this phase's — this phase only creates the launcher in a well-known dir.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .constants import NAME_PATTERN, is_valid_solet_name

# The generic console-script name the launcher points at (the
# ``[project.scripts]`` entry of ``agent_messaging_plugin``). One generic name
# on disk; the per-solet name is the SYMLINK, resolved to identity by
# install location — so no shipped surface carries a specific solet name.
CONSOLE_SCRIPT_NAME = "solet-bridge"

# Default operator-PATH bin dir for the launcher: user-writable, no sudo. The
# hydration shell step ensures it is on PATH.
DEFAULT_BIN_DIR = Path.home() / ".local" / "bin"


class CommandLauncherError(RuntimeError):
    """The per-solet command launcher could not be installed."""


@dataclass(frozen=True, slots=True)
class CommandLauncherResult:
    status: str  # "installed" | "repointed" | "already_installed"
    reason: str
    launcher_path: str
    target: str
    mcp_config_path: str


def _mcp_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


def _mcp_block(name: str, clone_root: Path) -> str:
    python = clone_root / ".venv" / "bin" / "python3"
    return (
        f"[mcp_servers.{name}]\n"
        f'command = "{python}"\n'
        'args = ["-m", "agent_messaging_plugin.mcp_bridge"]\n'
        'env_vars = ["CODEX_THREAD_ID"]\n\n'
        f"[mcp_servers.{name}.env]\n"
        f'SOLET_NAME = "{name}"\n'
        'AGENT_IDENTITY = "codex"\n'
        'AGENT_SESSION_LABEL = "Codex-Ambient"\n'
    )


def _read_mcp_config(config_path: Path, name: str) -> str:
    if not config_path.exists():
        return ""
    try:
        content = config_path.read_text(encoding="utf-8")
        parsed = tomllib.loads(content)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CommandLauncherError(f"could not read Codex config {config_path}: {exc}") from exc
    servers = parsed.get("mcp_servers")
    if isinstance(servers, dict) and name in servers:
        raise CommandLauncherError(
            f"{config_path} already has [mcp_servers.{name}] — refusing to overwrite "
            "an operator-managed Codex MCP configuration."
        )
    return content


def _append_mcp_block(config_path: Path, content: str, name: str, clone_root: Path) -> None:
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        separator = "" if not content or content.endswith("\n\n") else "\n"
        config_path.write_text(content + separator + _mcp_block(name, clone_root), encoding="utf-8")
    except OSError as exc:
        raise CommandLauncherError(
            f"could not write Codex MCP config {config_path}: {exc}"
        ) from exc


def install_command_launcher_at_birth(
    *,
    name: str,
    clone_root: Path,
    bin_dir: Path = DEFAULT_BIN_DIR,
    codex_config_path: Path | None = None,
) -> CommandLauncherResult:
    """Symlink ``<bin_dir>/<name>`` -> the newborn's ``solet-bridge`` console script.

    Raises :class:`CommandLauncherError` when the console script is missing (the
    venv must be provisioned + the plugin installed first), when a NON-symlink
    file already occupies the launcher path, or when Codex already has a table
    for this solet (never clobber an operator-managed configuration).
    """
    # Defense in depth: genesis validates the name first, but the launcher path
    # is `bin_dir / name`, so a bad name could escape bin_dir — refuse one here.
    if not is_valid_solet_name(name):
        raise CommandLauncherError(
            f"refusing to install a launcher for invalid solet name {name!r} "
            f"(must match {NAME_PATTERN.pattern})."
        )
    target = clone_root / ".venv" / "bin" / CONSOLE_SCRIPT_NAME
    if not target.is_file():
        raise CommandLauncherError(
            f"console script missing at {target} — the venv must be provisioned "
            f"and {CONSOLE_SCRIPT_NAME}'s plugin installed before the launcher."
        )
    config_path = codex_config_path or _mcp_config_path()
    config_content = _read_mcp_config(config_path, name)
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = bin_dir / name

    if launcher.is_symlink():
        if launcher.readlink() == target:
            launcher_result = CommandLauncherResult(
                status="already_installed",
                reason="launcher already points at this newborn's console script",
                launcher_path=str(launcher), target=str(target), mcp_config_path=str(config_path),
            )
        else:
            launcher.unlink()
            launcher.symlink_to(target)
            launcher_result = CommandLauncherResult(
                status="repointed",
                reason="launcher repointed to this newborn's console script",
                launcher_path=str(launcher), target=str(target), mcp_config_path=str(config_path),
            )
    elif launcher.exists():
        raise CommandLauncherError(
            f"{launcher} already exists and is not a symlink — refusing to clobber "
            "an operator file; move it aside and re-run."
        )
    else:
        launcher.symlink_to(target)
        launcher_result = CommandLauncherResult(
            status="installed",
            reason="per-solet command launcher installed on PATH",
            launcher_path=str(launcher), target=str(target), mcp_config_path=str(config_path),
        )
    _append_mcp_block(config_path, config_content, name, clone_root)
    return launcher_result


__all__ = [
    "CONSOLE_SCRIPT_NAME",
    "DEFAULT_BIN_DIR",
    "CommandLauncherError",
    "CommandLauncherResult",
    "install_command_launcher_at_birth",
]
