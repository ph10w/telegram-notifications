import asyncio
import ctypes
import ctypes.wintypes
import functools
import inspect
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import GeminiAuthRequiredError, GeminiUsageError
from .rate_limits import AccountRateLimitResult

LOGGER = logging.getLogger(__name__)

DEFAULT_GEMINI_USAGE_ARGS: tuple[str, ...] = (
    "--settings",
    '{"modelProvider":""}',
    "-p",
    "/usage",
    "--output-format",
    "json",
    "--print-timeout",
    "15s",
)
DEFAULT_GEMINI_USAGE_COMMAND: tuple[str, ...] = ("agy", *DEFAULT_GEMINI_USAGE_ARGS)
DEFAULT_GEMINI_USAGE_GROUP = "Gemini Models"
GEMINI_USAGE_TIMEOUT_SECONDS = 30.0
GEMINI_SHUTDOWN_TIMEOUT_SECONDS = 5.0

_WINDOW_SPECS: dict[str, tuple[str, int]] = {
    "5h": ("primary", 300),
    "weekly": ("secondary", 10_080),
}
_STRIPPED_API_KEY_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
_AUTH_REQUIRED_MARKERS = (
    "authentication required",
    "waiting for authentication",
    "not logged into antigravity",
    "accounts.google.com/o/oauth2/auth",
)
_AUTH_EMAIL_PATTERNS = (
    re.compile(r"applyAuthResult:\s*email=([^\s,]+)"),
    re.compile(r"authenticated successfully as\s+([^\s]+)"),
)
_LOG_FILE_FLAGS = ("--log-file", "--cli_log_file", "--cli-log-file")
_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _SubprocessTimeoutError(TimeoutError):
    """Internal timeout error preserving any stdout/stderr emitted before killing."""

    def __init__(self, stdout_bytes: bytes = b"", stderr_bytes: bytes = b"") -> None:
        super().__init__("Subprocess timed out.")
        self.stdout_bytes = stdout_bytes
        self.stderr_bytes = stderr_bytes


class _JobObjectBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.wintypes.DWORD),
        ("SchedulingClass", ctypes.wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    ]


class _JobObjectExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInfo),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@functools.lru_cache(maxsize=1)
def _windows_job_apis() -> tuple[Any, Any]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    handle_t = ctypes.c_void_p
    dword_t = ctypes.wintypes.DWORD
    bool_t = ctypes.wintypes.BOOL

    kernel32.CreateJobObjectW.restype = handle_t
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.SetInformationJobObject.restype = bool_t
    kernel32.SetInformationJobObject.argtypes = [
        handle_t,
        ctypes.c_int,
        ctypes.c_void_p,
        dword_t,
    ]
    kernel32.AssignProcessToJobObject.restype = bool_t
    kernel32.AssignProcessToJobObject.argtypes = [handle_t, handle_t]
    kernel32.CloseHandle.argtypes = [handle_t]
    ntdll.NtResumeProcess.argtypes = [handle_t]
    return kernel32, ntdll


def _as_bytes(value: str | bytes | None) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return value.encode("utf-8", errors="replace")


def _looks_like_auth_required(*texts: str) -> bool:
    combined = "\n".join(texts).lower()
    return any(marker in combined for marker in _AUTH_REQUIRED_MARKERS)


def _auth_required_error() -> GeminiAuthRequiredError:
    return GeminiAuthRequiredError(
        "Antigravity-CLI (agy) erfordert eine erneute Anmeldung (OAuth)."
    )


def _subprocess_options() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    options: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        startupinfo = startupinfo_cls()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        options["startupinfo"] = startupinfo
    return options


def _run_windows_no_child_process(
    command: tuple[str, ...],
    *,
    environment: Mapping[str, str],
    cwd: str,
    timeout_seconds: float,
) -> tuple[int, bytes, bytes] | None:
    """Run ``command`` on Windows in a Job Object that blocks child processes.

    ``agy.exe`` spawns a detached background auto-updater every 15 minutes
    without ``CREATE_NO_WINDOW``, which triggers Windows Terminal to flash a
    console window even when the parent process is hidden. Setting
    ``ActiveProcessLimit = 1`` blocks that child spawn in the kernel before any
    console host or Windows Terminal window can open, while ``agy -p /usage``
    itself completes normally.
    """
    if sys.platform != "win32":
        return None
    resolved = shutil.which(command[0]) or command[0]
    if resolved.lower().endswith((".cmd", ".bat")):
        LOGGER.warning(
            "GEMINI_USAGE_COMMAND points to a batch script (%s); "
            "skipping job-object isolation so a console window may briefly flash.",
            resolved,
        )
        return None

    kernel32, ntdll = _windows_job_apis()
    handle_t = ctypes.c_void_p

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None

    try:
        info = _JobObjectExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_ACTIVE_PROCESS | _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        info.BasicLimitInformation.ActiveProcessLimit = 1
        if not kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            return None

        options = _subprocess_options()
        options["creationflags"] = (
            options.get("creationflags", 0) | _CREATE_SUSPENDED
        )
        process = subprocess.Popen(
            (resolved, *command[1:]),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=dict(environment),
            **options,
        )
        try:
            proc_handle = handle_t(int(process._handle))  # type: ignore[attr-defined]
            if not kernel32.AssignProcessToJobObject(job, proc_handle):
                process.kill()
                process.communicate()
                return None
            ntdll.NtResumeProcess(proc_handle)
            stdout_bytes, stderr_bytes = process.communicate(timeout=timeout_seconds)
            return (
                process.returncode if process.returncode is not None else 1,
                stdout_bytes,
                stderr_bytes,
            )
        except subprocess.TimeoutExpired as exc:
            stdout_bytes = _as_bytes(exc.stdout)
            stderr_bytes = _as_bytes(exc.stderr)
            process.kill()
            with suppress(OSError, subprocess.SubprocessError):
                rem_out, rem_err = process.communicate(
                    timeout=GEMINI_SHUTDOWN_TIMEOUT_SECONDS
                )
                stdout_bytes += _as_bytes(rem_out)
                stderr_bytes += _as_bytes(rem_err)
            raise _SubprocessTimeoutError(stdout_bytes, stderr_bytes) from exc
    finally:
        kernel32.CloseHandle(job)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    converted = float(value)
    return converted if math.isfinite(converted) else None


def _remaining_fraction_to_used_percent(remaining_fraction: float) -> float:
    if remaining_fraction >= 1.0:
        return 0.0
    if remaining_fraction <= 0.0:
        return 100.0
    return min(99.9, max(0.1, round((1.0 - remaining_fraction) * 100.0, 1)))


def _parse_reset_time(value: object) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return int(datetime.fromisoformat(value.strip()).timestamp())
    except ValueError:
        return None


def _find_group(groups: list[object], group_name: str) -> dict[str, Any] | None:
    normalized_target = group_name.strip().lower()
    fallback: dict[str, Any] | None = None
    for entry in groups:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        if name == group_name:
            return entry
        if fallback is None and name.strip().lower() == normalized_target:
            fallback = entry
    return fallback


def normalize_gemini_usage_payload(
    raw_payload: object,
    *,
    group_name: str = DEFAULT_GEMINI_USAGE_GROUP,
    limit_id: str = "gemini",
) -> dict[str, Any]:
    """Convert ``agy -p /usage --output-format json`` output to rate-limit buckets."""
    if not isinstance(raw_payload, dict):
        return {}
    if raw_payload.get("status") == "ERROR":
        detail = raw_payload.get("error") or "Unknown Antigravity CLI error"
        raise GeminiUsageError(str(detail))

    command = raw_payload.get("command")
    if not isinstance(command, dict):
        return {}
    data = command.get("data")
    if not isinstance(data, dict):
        return {}
    groups = data.get("groups")
    if not isinstance(groups, list):
        return {}

    group = _find_group(groups, group_name)
    if group is None:
        return {}
    buckets = group.get("buckets")
    if not isinstance(buckets, list):
        return {}

    windows: dict[str, dict[str, Any]] = {}
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        spec = _WINDOW_SPECS.get(str(bucket.get("window", "")).strip().lower())
        if spec is None:
            continue
        slot_name, duration_minutes = spec
        if slot_name == "primary" and bucket.get("disabled") is True:
            windows[slot_name] = {
                "usedPercent": 0.0,
                "windowDurationMins": duration_minutes,
            }
            continue
        remaining = _number(bucket.get("remaining_fraction"))
        if remaining is None or not 0.0 <= remaining <= 1.0:
            continue
        window_payload: dict[str, Any] = {
            "usedPercent": _remaining_fraction_to_used_percent(remaining),
            "windowDurationMins": duration_minutes,
        }
        resets_at = _parse_reset_time(bucket.get("reset_time"))
        if resets_at is not None:
            window_payload["resetsAt"] = resets_at
        windows[slot_name] = window_payload

    if not windows:
        return {}
    return {"rateLimits": {"limitId": limit_id, **windows}}


def _parse_json_output(stdout_text: str) -> dict[str, Any] | None:
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _usage_error_detail(
    returncode: int,
    payload: dict[str, Any] | None,
    stdout_text: str,
    stderr_text: str,
) -> str | None:
    if returncode != 0:
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
        detail = stderr_text or stdout_text.strip() or f"exit code {returncode}"
        return f"Gemini usage query failed: {detail}"
    if payload is None:
        return "Antigravity CLI did not return valid JSON for /usage."
    if payload.get("status") == "ERROR":
        return str(payload.get("error") or "Unknown Antigravity CLI error")
    return None


def _command_has_log_file_flag(command: tuple[str, ...]) -> bool:
    for arg in command[1:]:
        if arg in _LOG_FILE_FLAGS:
            return True
        if any(arg.startswith(f"{flag}=") for flag in _LOG_FILE_FLAGS):
            return True
    return False


def _command_with_log_file(command: tuple[str, ...], log_path: Path) -> tuple[str, ...]:
    if not command or _command_has_log_file_flag(command):
        return command
    return (command[0], "--log-file", str(log_path), *command[1:])


def extract_account_email_from_log(log_text: str) -> str | None:
    """Extract the authenticated Google account email from an ``agy`` log."""
    for pattern in _AUTH_EMAIL_PATTERNS:
        matches = pattern.findall(log_text)
        if matches:
            candidate = str(matches[-1]).strip()
            if candidate and "@" in candidate:
                return candidate
    return None


def _read_account_email_from_log_file(log_path: Path) -> str | None:
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return extract_account_email_from_log(log_text)


def _clean_environment(
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    environment = dict(os.environ)
    for key in _STRIPPED_API_KEY_VARS:
        environment.pop(key, None)
    if overrides is not None:
        environment.update(overrides)
    return environment


class GeminiUsageClient:
    """Runs the local Antigravity CLI ``/usage`` command and parses its JSON output."""

    def __init__(
        self,
        command: tuple[str, ...] = DEFAULT_GEMINI_USAGE_COMMAND,
        *,
        environment: Mapping[str, str] | None = None,
        timeout_seconds: float = GEMINI_USAGE_TIMEOUT_SECONDS,
    ) -> None:
        self._command = command
        self._environment = _clean_environment(environment)
        self._timeout_seconds = timeout_seconds

    async def read_usage(self) -> dict[str, Any]:
        payload, _ = await self.read_usage_with_email()
        return payload

    async def read_usage_with_email(self) -> tuple[dict[str, Any], str | None]:
        log_temp_dir: tempfile.TemporaryDirectory[str] | None = None
        command = self._command
        log_path: Path | None = None
        if command and not _command_has_log_file_flag(command):
            log_temp_dir = tempfile.TemporaryDirectory(prefix="tg-agy-log-")
            log_path = Path(log_temp_dir.name) / "agy.log"
            command = _command_with_log_file(command, log_path)
        try:
            returncode, stdout_bytes, stderr_bytes = await self._run_command(command)
            account_email = (
                _read_account_email_from_log_file(log_path)
                if log_path is not None
                else None
            )
        finally:
            if log_temp_dir is not None:
                with suppress(OSError):
                    log_temp_dir.cleanup()

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        payload = _parse_json_output(stdout_text)

        error_detail = _usage_error_detail(
            returncode, payload, stdout_text, stderr_text
        )
        if error_detail is not None:
            if _looks_like_auth_required(error_detail, stdout_text, stderr_text):
                raise _auth_required_error()
            raise GeminiUsageError(error_detail)
        assert payload is not None
        return payload, account_email

    async def _run_command(
        self, command: tuple[str, ...] | None = None
    ) -> tuple[int, bytes, bytes]:
        effective_command = self._command if command is None else command
        cwd = tempfile.gettempdir()
        if sys.platform == "win32":
            try:
                isolated_result = await asyncio.to_thread(
                    _run_windows_no_child_process,
                    effective_command,
                    environment=self._environment,
                    cwd=cwd,
                    timeout_seconds=self._timeout_seconds,
                )
            except _SubprocessTimeoutError as exc:
                self._raise_for_timeout(exc.stdout_bytes, exc.stderr_bytes, exc)
            except TimeoutError as exc:
                raise GeminiUsageError(
                    "Timed out querying Gemini usage via the Antigravity CLI."
                ) from exc
            except OSError as exc:
                raise GeminiUsageError(
                    f"Could not start Antigravity CLI: {exc}"
                ) from exc
            if isolated_result is not None:
                return isolated_result
        return await self._run_asyncio_subprocess(cwd, effective_command)

    @staticmethod
    def _raise_for_timeout(
        stdout_bytes: bytes, stderr_bytes: bytes, cause: BaseException
    ) -> None:
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        if _looks_like_auth_required(stdout_text, stderr_text):
            raise _auth_required_error() from cause
        raise GeminiUsageError(
            "Timed out querying Gemini usage via the Antigravity CLI."
        ) from cause

    async def _run_asyncio_subprocess(
        self, cwd: str, command: tuple[str, ...] | None = None
    ) -> tuple[int, bytes, bytes]:
        effective_command = self._command if command is None else command
        try:
            process = await asyncio.create_subprocess_exec(
                *effective_command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=self._environment,
                **_subprocess_options(),
            )
        except OSError as exc:
            raise GeminiUsageError(
                f"Could not start Antigravity CLI: {exc}"
            ) from exc

        stdout_buffer = bytearray()
        stderr_buffer = bytearray()

        async def _drain_stream(
            stream: asyncio.StreamReader | None, target: bytearray
        ) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    return
                target.extend(chunk)

        try:
            if (
                process.stdout is None
                or process.stderr is None
                or not isinstance(process.stdout, asyncio.StreamReader)
                or not isinstance(process.stderr, asyncio.StreamReader)
            ):
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(), timeout=self._timeout_seconds
                )
            else:
                await asyncio.wait_for(
                    asyncio.gather(
                        _drain_stream(process.stdout, stdout_buffer),
                        _drain_stream(process.stderr, stderr_buffer),
                        process.wait(),
                    ),
                    timeout=self._timeout_seconds,
                )
                stdout_bytes = bytes(stdout_buffer)
                stderr_bytes = bytes(stderr_buffer)
        except TimeoutError as exc:
            await self._terminate_process(process)
            self._raise_for_timeout(
                bytes(stdout_buffer), bytes(stderr_buffer), exc
            )
        return (
            process.returncode if process.returncode is not None else 1,
            stdout_bytes,
            stderr_bytes,
        )

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if sys.platform == "win32":
            with suppress(OSError, subprocess.SubprocessError):
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                    check=False,
                    timeout=GEMINI_SHUTDOWN_TIMEOUT_SECONDS,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **_subprocess_options(),
                )
        else:
            with suppress(ProcessLookupError):
                process.kill()
        with suppress(TimeoutError, OSError):
            await asyncio.wait_for(
                process.communicate(), timeout=GEMINI_SHUTDOWN_TIMEOUT_SECONDS
            )


class GeminiUsageRateLimitReader:
    """Reads normalized Gemini rate-limit windows from the local Antigravity CLI."""

    def __init__(
        self,
        command: tuple[str, ...] = DEFAULT_GEMINI_USAGE_COMMAND,
        *,
        group_name: str = DEFAULT_GEMINI_USAGE_GROUP,
        limit_id: str = "gemini",
        client_factory: Callable[[tuple[str, ...]], GeminiUsageClient] | None = None,
    ) -> None:
        self._command = command
        self._group_name = group_name
        self._limit_id = limit_id
        self._client_factory = client_factory or self._create_client

    async def read_rate_limits(self) -> dict[str, Any]:
        payload, _ = await self.read_rate_limits_with_email()
        return payload

    async def read_rate_limits_with_email(
        self,
    ) -> tuple[dict[str, Any], str | None]:
        client = self._client_factory(self._command)
        combined_reader = getattr(client, "read_usage_with_email", None)
        if inspect.iscoroutinefunction(combined_reader):
            raw_payload, account_email = await combined_reader()
        else:
            raw_payload = await client.read_usage()
            account_email = None
        normalized = normalize_gemini_usage_payload(
            raw_payload,
            group_name=self._group_name,
            limit_id=self._limit_id,
        )
        return normalized, account_email

    async def read_active_rate_limits(self) -> tuple[AccountRateLimitResult, ...]:
        payload, account_email = await self.read_rate_limits_with_email()
        cleaned_email = (
            account_email.strip()
            if isinstance(account_email, str) and account_email.strip()
            else None
        )
        account_id = cleaned_email.lower() if cleaned_email is not None else "default"
        return (AccountRateLimitResult(account_id, payload, cleaned_email),)

    @staticmethod
    def _create_client(command: tuple[str, ...]) -> GeminiUsageClient:
        return GeminiUsageClient(command)
