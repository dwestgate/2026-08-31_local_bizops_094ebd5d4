"""Bounded process, HTTP, and atomic-file primitives for setup operations."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from .setup_adapter_contract import JsonObject, JsonValue

_OUTPUT_LIMIT = 4096
_HTTP_JSON_LIMIT = 16 * 1024 * 1024


class _Headers(Protocol):
    def get(self, name: str, default: str | None = None) -> str | None: ...


class _HttpBody(Protocol):
    headers: _Headers

    def read(self, amount: int = -1) -> bytes: ...


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """Public-safe command metadata; streams remain private to the adapter."""

    returncode: int | None
    timed_out: bool
    duration_ms: int
    stdout: str
    stderr: str
    executable_missing: bool = False
    launch_error: str | None = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_bytes: int = -1
    stderr_bytes: int = -1

    def __post_init__(self) -> None:
        """Record the original stream sizes even for hermetic outcomes."""
        stdout_bytes = len(self.stdout.encode("utf-8"))
        stderr_bytes = len(self.stderr.encode("utf-8"))
        if self.stdout_bytes < 0:
            object.__setattr__(self, "stdout_bytes", stdout_bytes)
        if self.stderr_bytes < 0:
            object.__setattr__(self, "stderr_bytes", stderr_bytes)
        if self.stdout_bytes < stdout_bytes or self.stderr_bytes < stderr_bytes:
            raise ValueError("command stream byte count is smaller than captured output")
        if self.stdout_truncated != (self.stdout_bytes > stdout_bytes):
            raise ValueError("stdout truncation metadata does not match its byte count")
        if self.stderr_truncated != (self.stderr_bytes > stderr_bytes):
            raise ValueError("stderr truncation metadata does not match its byte count")

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Runtime(Protocol):
    """Injectable host boundary used by hermetic setup fixtures."""

    home: Path

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome: ...

    def http_json(
        self,
        url: str,
        *,
        timeout_seconds: int,
        payload: JsonObject | None = None,
    ) -> tuple[int, JsonValue]: ...

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None: ...


def resolve_executable(runtime: Runtime, name: str) -> str | None:
    """Resolve one approved executable through the platform-owned lookup tool."""

    outcome = runtime.run(("/usr/bin/which", name), timeout_seconds=5)
    candidate = outcome.stdout.strip()
    if not outcome.ok or "\n" in candidate or not candidate or not Path(candidate).is_absolute():
        return None
    return candidate


class SystemRuntime:
    """Production host boundary with fixed vectors and capped I/O."""

    def __init__(self, *, home: Path | None = None) -> None:
        self.home = Path.home() if home is None else home

    def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: int,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandOutcome:
        started = time.monotonic()
        environment = self._environment(extra_env)
        try:
            completed = subprocess.run(  # noqa: S603 - every vector is registry-owned
                argv,
                cwd=cwd,
                env=environment,
                input=input_text,
                capture_output=True,
                check=False,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return CommandOutcome(
                returncode=None,
                timed_out=True,
                duration_ms=int((time.monotonic() - started) * 1000),
                stdout="",
                stderr="",
            )
        except FileNotFoundError as exc:
            return CommandOutcome(
                returncode=None,
                timed_out=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                stdout="",
                stderr="",
                executable_missing=True,
                launch_error=str(exc),
            )
        except OSError as exc:
            return CommandOutcome(
                returncode=None,
                timed_out=False,
                duration_ms=int((time.monotonic() - started) * 1000),
                stdout="",
                stderr="",
                launch_error=str(exc),
            )
        return bounded_command_outcome(
            returncode=completed.returncode,
            timed_out=False,
            duration_ms=int((time.monotonic() - started) * 1000),
            stdout=completed.stdout,
            stderr=completed.stderr,
        )

    def _environment(self, extra_env: dict[str, str] | None) -> dict[str, str]:
        environment = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        if extra_env:
            environment.update(extra_env)
        return environment


    def http_json(
        self,
        url: str,
        *,
        timeout_seconds: int,
        payload: JsonObject | None = None,
    ) -> tuple[int, JsonValue]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
                body = _read_bounded_http_body(cast(_HttpBody, response))
                value: object = json.loads(body)
                return response.status, cast(JsonValue, value)
        except urllib.error.HTTPError as exc:
            return exc.code, None

    def atomic_write(self, path: Path, content: str, *, mode: int) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(mode)
            temporary.replace(path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary.exists():
                temporary.unlink()


def bounded_command_outcome(
    *,
    returncode: int | None,
    timed_out: bool,
    duration_ms: int,
    stdout: str,
    stderr: str,
    executable_missing: bool = False,
    launch_error: str | None = None,
) -> CommandOutcome:
    """Build an outcome with byte-bounded streams and explicit overflow facts."""
    capped_stdout, stdout_truncated, stdout_bytes = _cap_stream(stdout)
    capped_stderr, stderr_truncated, stderr_bytes = _cap_stream(stderr)
    return CommandOutcome(
        returncode=returncode,
        timed_out=timed_out,
        duration_ms=duration_ms,
        stdout=capped_stdout,
        stderr=capped_stderr,
        executable_missing=executable_missing,
        launch_error=launch_error,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        stdout_bytes=stdout_bytes,
        stderr_bytes=stderr_bytes,
    )


def _cap_stream(stream: str) -> tuple[str, bool, int]:
    encoded = stream.encode("utf-8")
    byte_count = len(encoded)
    if byte_count <= _OUTPUT_LIMIT:
        return stream, False, byte_count
    return encoded[:_OUTPUT_LIMIT].decode("utf-8", errors="ignore"), True, byte_count


def _read_bounded_http_body(
    response: _HttpBody,
    *,
    limit: int = _HTTP_JSON_LIMIT,
) -> bytes:
    """Read one HTTP body with byte-counted overflow and truncation checks."""

    declared_text = response.headers.get("Content-Length")
    declared: int | None = None
    if declared_text is not None:
        try:
            declared = int(declared_text)
        except ValueError as exc:
            raise ValueError(f"HTTP JSON response has invalid Content-Length {declared_text!r}") from exc
        if declared < 0:
            raise ValueError(f"HTTP JSON response has invalid Content-Length {declared}")
        if declared > limit:
            raise ValueError(
                "HTTP JSON response body is too large: "
                f"observed {declared} bytes from Content-Length; limit is {limit} bytes"
            )

    body = response.read(limit + 1)
    observed = len(body)
    if observed > limit:
        raise ValueError(
            "HTTP JSON response body is too large: "
            f"observed at least {observed} bytes; limit is {limit} bytes"
        )
    if declared is not None and observed != declared:
        raise ValueError(
            "HTTP JSON response body is truncated: "
            f"observed {observed} bytes; Content-Length declares {declared} bytes"
        )
    return body


def read_json_object(path: Path) -> JsonObject | None:
    """Read a public JSON object, returning ``None`` on absence or invalidity."""

    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or not all(isinstance(key, str) for key in raw):
        return None
    return cast(JsonObject, raw)


__all__ = ["CommandOutcome", "Runtime", "SystemRuntime", "read_json_object"]
