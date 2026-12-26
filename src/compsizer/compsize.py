# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Btrfs scans with ``compsize`` and size estimates with ``du``."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from compsizer.filesystem import FilesystemDetector
from compsizer.models import (
    CompressionStatus,
    CompressionTypeStats,
    ScanMethod,
    ScanResult,
    ScanRunner,
    ScanState,
    diagnostic_text,
)

# Do not resolve elevated commands through the user's environment PATH.
SYSTEM_EXECUTABLE_DIRECTORIES: tuple[str, ...] = (
    (
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
    )
    if os.name != "nt"
    else ()
)


SYSTEM_EXECUTABLE_PATH = os.pathsep.join(SYSTEM_EXECUTABLE_DIRECTORIES)


BTRFS_COMPRESSED_TYPES = frozenset(("zlib", "lzo", "zstd"))


BTRFS_UNCOMPRESSED_TYPES = frozenset(("none", "prealloc"))


@dataclass(frozen=True, slots=True)
class ParsedCompsizeReport:
    """Represent byte totals, type rows, and findings from a report."""

    disk_usage_bytes: int
    uncompressed_bytes: int
    referenced_bytes: int
    compression_type_stats: tuple[CompressionTypeStats, ...] = ()
    warning: str | None = None
    empty: bool = False
    compression_status: CompressionStatus = CompressionStatus.UNKNOWN
    files_scanned: int | None = None

    @property
    def compression_types(self) -> tuple[str, ...]:
        """Return the distinct type labels in this report."""

        return tuple(stats.type_name for stats in self.compression_type_stats)

    def status_for_scan(self, *, complete: bool) -> CompressionStatus:
        """Avoid reporting no compression when a scan did not finish."""

        if self.compression_status is CompressionStatus.PRESENT:
            return CompressionStatus.PRESENT
        if not complete:
            return CompressionStatus.UNKNOWN
        return self.compression_status


@dataclass(frozen=True, slots=True)
class _CompsizeAttempt:
    """Represent a scan result with permission or authentication retry details."""

    result: ScanResult
    permission_required: bool = False
    sudo_authentication_failed: bool = False


class CompsizeParseError(ValueError):
    """Report output that cannot be interpreted as a compsize report."""


def _is_empty_report_message(message: str) -> bool:
    """Return whether one compsize line reports an empty input."""

    normalized = message.strip().casefold()
    if normalized in {"no files", "no files."}:
        return True
    return re.match(r"processed\s+0\s+files\b", normalized) is not None


def _is_empty_compsize_report(stdout: str, stderr: str) -> bool:
    """Recognize compsize's normal empty-input response."""

    stdout_messages = [line.strip() for line in stdout.splitlines() if line.strip()]
    if stdout_messages:
        return (
            len(stdout_messages) == 1
            and _is_empty_report_message(stdout_messages[0])
            and not stderr.strip()
        )
    stderr_messages = [line.strip() for line in stderr.splitlines() if line.strip()]
    return bool(stderr_messages) and all(
        _is_empty_report_message(message) for message in stderr_messages
    )


def _parse_byte_columns(tokens: list[str], line: str) -> tuple[int, int, int]:
    """Parse the three byte columns from one compsize data row."""

    if len(tokens) < 5:
        raise CompsizeParseError(f"Incomplete compsize data row: {line.strip()!r}")
    try:
        values = (int(tokens[2]), int(tokens[3]), int(tokens[4]))
    except ValueError as exc:
        raise CompsizeParseError(
            f"Invalid byte value in compsize row: {line.strip()!r}"
        ) from exc
    if any(value < 0 for value in values):
        raise CompsizeParseError(
            f"Negative byte value in compsize row: {line.strip()!r}"
        )
    return values


def parse_compsize_output(stdout: str, stderr: str = "") -> ParsedCompsizeReport:
    """Parse byte-oriented ``compsize`` output.

    :param stdout: Standard output from ``compsize -b -x``.
    :param stderr: Standard error from the same process.
    :returns: The last complete report found in the output.
    :raises CompsizeParseError: If no complete total row is present.
    """

    if _is_empty_compsize_report(stdout, stderr):
        return ParsedCompsizeReport(
            disk_usage_bytes=0,
            uncompressed_bytes=0,
            referenced_bytes=0,
            warning=None,
            empty=True,
            compression_status=CompressionStatus.ABSENT,
            files_scanned=0,
        )

    total: tuple[int, int, int] | None = None
    type_totals: dict[str, list[int]] = {}
    files_scanned: int | None = None
    has_compressed_data = False
    has_unknown_type_data = False
    has_data_type_row = False
    for line in stdout.splitlines():
        tokens = line.split()
        if not tokens:
            continue
        if (
            len(tokens) >= 3
            and tokens[0].casefold() == "processed"
            and tokens[2].casefold().startswith("file")
        ):
            total = None
            type_totals = {}
            try:
                reported_file_count = int(tokens[1])
            except ValueError:
                files_scanned = None
            else:
                files_scanned = (
                    reported_file_count if reported_file_count >= 0 else None
                )
            has_compressed_data = False
            has_unknown_type_data = False
            has_data_type_row = False
            continue
        if tokens[0].upper() == "TOTAL":
            total = _parse_byte_columns(tokens, line)
            continue
        if len(tokens) < 5 or not tokens[1].endswith("%"):
            continue
        try:
            type_sizes = _parse_byte_columns(tokens, line)
        except CompsizeParseError:
            continue
        type_name = tokens[0]
        totals = type_totals.setdefault(type_name, [0, 0, 0])
        for index, size in enumerate(type_sizes):
            totals[index] += size
        if any(type_sizes):
            has_data_type_row = True
            normalized_type = type_name.casefold()
            if normalized_type in BTRFS_COMPRESSED_TYPES:
                has_compressed_data = True
            elif normalized_type not in BTRFS_UNCOMPRESSED_TYPES:
                has_unknown_type_data = True

    if total is None:
        processed_zero = any(
            _is_empty_report_message(line) for line in stdout.splitlines()
        )
        if processed_zero and not stderr.strip():
            return ParsedCompsizeReport(
                0,
                0,
                0,
                empty=True,
                compression_status=CompressionStatus.ABSENT,
                files_scanned=0,
            )
        detail = diagnostic_text(stderr) or "No TOTAL row was found."
        raise CompsizeParseError(f"Could not parse compsize output: {detail}")

    warning = diagnostic_text(stderr) or None
    if has_compressed_data:
        compression_status = CompressionStatus.PRESENT
    elif (
        warning is not None
        or has_unknown_type_data
        or (any(total) and not has_data_type_row)
    ):
        compression_status = CompressionStatus.UNKNOWN
    else:
        compression_status = CompressionStatus.ABSENT
    compression_type_stats = tuple(
        CompressionTypeStats(
            type_name=type_name,
            disk_usage_bytes=type_sizes[0],
            uncompressed_bytes=type_sizes[1],
        )
        for type_name, type_sizes in type_totals.items()
    )
    return ParsedCompsizeReport(
        disk_usage_bytes=total[0],
        uncompressed_bytes=total[1],
        referenced_bytes=total[2],
        compression_type_stats=compression_type_stats,
        warning=warning,
        compression_status=compression_status,
        files_scanned=files_scanned,
    )


@dataclass(frozen=True, slots=True)
class _DuMeasurement:
    """Keep one ``du`` size with any diagnostics from that traversal."""

    size_bytes: int | None
    warning: str | None = None
    error: str | None = None


class DuRunner:
    """Measure apparent and allocated directory sizes with GNU ``du``."""

    def __init__(self, executable: str = "du") -> None:
        self.executable = executable
        self._processes: set[asyncio.subprocess.Process] = set()

    async def scan(self, path: Path) -> ScanResult:
        """Return ``du`` size estimates for one directory."""

        allocated = await self._measure(path, apparent=False)
        apparent = await self._measure(path, apparent=True)
        messages: list[str] = []
        for label, measurement in (
            ("allocated space", allocated),
            ("apparent size", apparent),
        ):
            if measurement.error:
                messages.append(f"Could not measure {label}: {measurement.error}")
            if measurement.warning:
                messages.append(measurement.warning)

        if allocated.size_bytes is None and apparent.size_bytes is None:
            detail = "; ".join(messages) or "du did not return a size."
            return ScanResult.error_result(
                path,
                detail,
                scan_method=ScanMethod.DU,
            )

        return ScanResult(
            path=path,
            state=ScanState.COMPLETE,
            disk_usage_bytes=allocated.size_bytes,
            uncompressed_bytes=apparent.size_bytes,
            warning=" ".join(messages) or None,
            is_estimate=True,
            scan_method=ScanMethod.DU,
        )

    async def _measure(self, path: Path, *, apparent: bool) -> _DuMeasurement:
        """Run one allocated-space or apparent-size traversal."""

        command = [
            self.executable,
            "--summarize",
            "--block-size=1",
            "--one-file-system",
        ]
        if apparent:
            command.append("--apparent-size")
        command.extend(("--", os.fspath(path)))
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
            )
        except FileNotFoundError:
            return _DuMeasurement(
                None,
                error=f"{self.executable!r} was not found in PATH.",
            )
        except OSError as exc:
            return _DuMeasurement(None, error=f"Unable to start du: {exc}")

        self._processes.add(process)
        try:
            stdout_bytes, stderr_bytes = await process.communicate()
        except asyncio.CancelledError:
            await self._terminate_process(process)
            raise
        finally:
            self._processes.discard(process)

        size_bytes = self._parse_size(stdout_bytes)
        diagnostic = diagnostic_text(stderr_bytes.decode(errors="replace")) or None
        exit_code = process.returncode
        if size_bytes is None:
            detail = diagnostic or "du returned no size."
            if exit_code not in (None, 0) and diagnostic is None:
                detail = f"du exited with status {exit_code} without a size."
            return _DuMeasurement(None, error=detail)
        if exit_code not in (None, 0) and diagnostic is None:
            diagnostic = f"du exited with status {exit_code}; totals may be partial."
        return _DuMeasurement(size_bytes, warning=diagnostic)

    @staticmethod
    def _parse_size(stdout: bytes) -> int | None:
        """Parse the byte count before ``du``'s tab-separated path."""

        first_line = stdout.partition(b"\n")[0]
        size_text, separator, _path = first_line.partition(b"\t")
        if not separator or not size_text.isdigit():
            return None
        return int(size_text)

    async def close(self) -> None:
        """Terminate active ``du`` processes."""

        processes = tuple(self._processes)
        if processes:
            await asyncio.gather(
                *(self._terminate_process(process) for process in processes),
                return_exceptions=True,
            )

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        """Terminate one ``du`` process and drain its pipes."""

        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout=1.0)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.communicate()


PrivilegeAuthorization = Callable[[Sequence[str]], Awaitable[bool]]


class CompsizeRunner:
    """Run ``compsize`` and request elevation only when a scan needs it."""

    def __init__(
        self,
        executable: str = "compsize",
        *,
        sudo_executable: str = "sudo",
        authorization_callback: PrivilegeAuthorization | None = None,
        fallback_runner: ScanRunner | None = None,
    ) -> None:
        self.executable = executable
        self.sudo_executable = sudo_executable
        self.authorization_callback = authorization_callback
        self.fallback_runner: ScanRunner = (
            fallback_runner if fallback_runner is not None else DuRunner()
        )
        self._processes: set[asyncio.subprocess.Process] = set()
        effective_uid = getattr(os, "geteuid", None)
        self._running_as_root: bool = callable(effective_uid) and effective_uid() == 0
        self._sudo_enabled: bool = False
        self._authorization_declined: bool = False
        self._authorization_lock: asyncio.Lock = asyncio.Lock()

    async def scan(self, path: Path) -> ScanResult:
        """Scan one path and attach its filesystem and measurement backend."""

        filesystem_type = await asyncio.to_thread(
            FilesystemDetector.filesystem_type_for_path,
            path,
        )
        result = await self._scan_with_privilege_policy(path)
        return replace(result, filesystem_type=filesystem_type)

    async def _scan_with_privilege_policy(self, path: Path) -> ScanResult:
        """Scan ``path``, offering one sudo prompt after a permission failure."""

        if self._running_as_root:
            return (await self._run_scan(path, elevated=False)).result

        if self._authorization_declined:
            return await self._fallback_scan(
                path,
                "Elevated scans were declined; showing du estimates.",
            )

        if self._sudo_enabled:
            attempt = await self._run_scan(path, elevated=True)
            if not attempt.sudo_authentication_failed:
                return attempt.result
            return await self._reauthorize(path)

        attempt = await self._run_scan(path, elevated=False)
        if not attempt.permission_required:
            return attempt.result
        return await self._enable_elevated_scans(path)

    def reset_privilege_decision(self) -> None:
        """Allow another authorization prompt after an explicit refresh."""

        self._authorization_declined = False

    async def _enable_elevated_scans(self, path: Path) -> ScanResult:
        """Retry one permission-denied scan as root and authorize if needed."""

        async with self._authorization_lock:
            if self._sudo_enabled:
                attempt = await self._run_scan(path, elevated=True)
                if not attempt.sudo_authentication_failed:
                    return attempt.result
                self._sudo_enabled = False
                self._authorization_declined = False
                return await self._request_authorization(path)

            if self._authorization_declined:
                return await self._fallback_scan(
                    path,
                    "Elevated scans were declined; showing du estimates.",
                )

            return await self._request_authorization(path)

    async def _reauthorize(self, path: Path) -> ScanResult:
        """Ask for authorization again when sudo credentials have expired."""

        async with self._authorization_lock:
            if self._sudo_enabled:
                attempt = await self._run_scan(path, elevated=True)
                if not attempt.sudo_authentication_failed:
                    return attempt.result
                self._sudo_enabled = False
                self._authorization_declined = False
            if self._authorization_declined:
                return await self._fallback_scan(
                    path,
                    "Sudo authorization was declined; showing du estimates.",
                )
            return await self._request_authorization(path)

    async def _request_authorization(self, path: Path) -> ScanResult:
        """Prompt once, then retry with sudo without an in-app password prompt."""

        command = self._authorization_command()
        if command is None:
            self._authorization_declined = True
            return await self._fallback_scan(
                path,
                "Sudo or compsize was not found in trusted system directories; "
                "showing du estimates.",
            )
        if self.authorization_callback is None:
            self._authorization_declined = True
            return await self._fallback_scan(
                path,
                "Elevated scans are unavailable; showing du estimates.",
            )

        if not await self.authorization_callback(command):
            self._authorization_declined = True
            return await self._fallback_scan(
                path,
                "Sudo authorization was declined or failed; showing du estimates.",
            )

        attempt = await self._run_scan(path, elevated=True)
        if attempt.sudo_authentication_failed:
            self._authorization_declined = True
            return await self._fallback_scan(
                path,
                "Sudo could not run compsize; showing du estimates.",
            )

        self._sudo_enabled = True
        return attempt.result

    async def _fallback_scan(self, path: Path, reason: str) -> ScanResult:
        """Return unprivileged ``du`` estimates after elevation is unavailable."""

        result = await self.fallback_runner.scan(path)
        if result.state is ScanState.ERROR:
            detail = result.error or "du could not measure this directory."
            return replace(result, error=f"{reason} {detail}")
        warning = " ".join(part for part in (reason, result.warning) if part)
        return replace(result, warning=warning)

    def _authorization_command(self) -> list[str] | None:
        """Build a sudo command that can authenticate without scanning data."""

        sudo_path = self._trusted_executable_path(self.sudo_executable)
        executable_path = self._trusted_executable_path(self.executable)
        if sudo_path is None or executable_path is None:
            return None
        return [sudo_path, "--", executable_path, "--help"]

    @staticmethod
    def _trusted_executable_path(executable: str) -> str | None:
        """Resolve an elevated command from system paths, not a user PATH."""

        if not SYSTEM_EXECUTABLE_PATH:
            return None
        candidate = shutil.which(executable, path=SYSTEM_EXECUTABLE_PATH)
        if candidate is None:
            return None
        try:
            resolved = Path(candidate).resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if not resolved.is_file():
            return None
        for directory in SYSTEM_EXECUTABLE_PATH.split(os.pathsep):
            try:
                trusted_directory = Path(directory).resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if resolved.is_relative_to(trusted_directory):
                return os.fspath(resolved)
        return None

    async def _run_scan(self, path: Path, *, elevated: bool) -> _CompsizeAttempt:
        """Run one scan and classify permission and sudo failures."""

        command = [self.executable, "-b", "-x", "--", os.fspath(path)]
        if self._running_as_root and not elevated:
            executable_path = self._trusted_executable_path(self.executable)
            if executable_path is None:
                message = (
                    f"Unable to run {self.executable!r}: executable not found "
                    "in trusted system directories."
                )
                return _CompsizeAttempt(
                    ScanResult.error_result(
                        path,
                        message,
                        scan_method=ScanMethod.COMPSIZE,
                    )
                )
            command = [executable_path, "-b", "-x", "--", os.fspath(path)]
        if elevated:
            sudo_path = self._trusted_executable_path(self.sudo_executable)
            executable_path = self._trusted_executable_path(self.executable)
            if sudo_path is None or executable_path is None:
                missing = []
                if sudo_path is None:
                    missing.append(f"sudo executable {self.sudo_executable!r}")
                if executable_path is None:
                    missing.append(f"compsize executable {self.executable!r}")
                message = (
                    "Unable to start elevated scans; these trusted executables were "
                    f"not found: {', '.join(missing)}."
                )
                return _CompsizeAttempt(
                    ScanResult.error_result(
                        path,
                        message,
                        scan_method=ScanMethod.COMPSIZE,
                    )
                )
            command = [
                sudo_path,
                "-n",
                "--",
                executable_path,
                "-b",
                "-x",
                "--",
                os.fspath(path),
            ]
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
            )
        except FileNotFoundError:
            executable_name = "sudo" if elevated else "compsize"
            message = (
                f"Unable to start {executable_name} executable {command[0]!r}: "
                "file not found."
            )
            return _CompsizeAttempt(
                ScanResult.error_result(
                    path,
                    message,
                    scan_method=ScanMethod.COMPSIZE,
                )
            )
        except OSError as exc:
            executable_name = "sudo" if elevated else "compsize"
            return _CompsizeAttempt(
                ScanResult.error_result(
                    path,
                    f"Unable to start {executable_name} executable "
                    f"{command[0]!r}: {exc}",
                    scan_method=ScanMethod.COMPSIZE,
                )
            )

        self._processes.add(process)
        try:
            stdout_bytes, stderr_bytes = await process.communicate()
        except asyncio.CancelledError:
            await self._terminate_process(process)
            raise
        finally:
            self._processes.discard(process)

        stdout = stdout_bytes.decode(errors="replace")
        stderr = stderr_bytes.decode(errors="replace")
        exit_code = process.returncode
        sudo_authentication_failed = (
            elevated and exit_code not in (None, 0) and self._is_sudo_failure(stderr)
        )
        if sudo_authentication_failed:
            return _CompsizeAttempt(
                ScanResult.error_result(
                    path,
                    diagnostic_text(stderr) or "Sudo could not run compsize.",
                    exit_code=exit_code,
                    scan_method=ScanMethod.COMPSIZE,
                ),
                sudo_authentication_failed=True,
            )

        permission_required = self._has_permission_error(stderr)
        try:
            report = parse_compsize_output(stdout, stderr)
        except CompsizeParseError as exc:
            detail = diagnostic_text(stderr)
            message = str(exc)
            if detail and detail not in message:
                message = f"{message} ({detail})"
            return _CompsizeAttempt(
                ScanResult.error_result(
                    path,
                    message,
                    exit_code=exit_code,
                    scan_method=ScanMethod.COMPSIZE,
                ),
                permission_required=permission_required,
            )

        if report.empty:
            return _CompsizeAttempt(
                ScanResult(
                    path=path,
                    state=ScanState.COMPLETE,
                    disk_usage_bytes=0,
                    uncompressed_bytes=0,
                    referenced_bytes=0,
                    warning=report.warning,
                    exit_code=exit_code,
                    scan_method=ScanMethod.COMPSIZE,
                    files_scanned=report.files_scanned,
                    compression_status=report.status_for_scan(
                        complete=not permission_required and exit_code in (None, 0)
                    ),
                ),
                permission_required=permission_required,
            )
        if permission_required:
            return _CompsizeAttempt(
                ScanResult(
                    path=path,
                    state=ScanState.ERROR,
                    disk_usage_bytes=report.disk_usage_bytes,
                    uncompressed_bytes=report.uncompressed_bytes,
                    referenced_bytes=report.referenced_bytes,
                    compression_type_stats=report.compression_type_stats,
                    warning=report.warning,
                    error=diagnostic_text(stderr),
                    exit_code=exit_code,
                    scan_method=ScanMethod.COMPSIZE,
                    files_scanned=report.files_scanned,
                    compression_status=report.status_for_scan(complete=False),
                ),
                permission_required=True,
            )
        if exit_code not in (None, 0):
            error = (
                diagnostic_text(stderr) or f"compsize exited with status {exit_code}."
            )
            return _CompsizeAttempt(
                ScanResult(
                    path=path,
                    state=ScanState.ERROR,
                    disk_usage_bytes=report.disk_usage_bytes,
                    uncompressed_bytes=report.uncompressed_bytes,
                    referenced_bytes=report.referenced_bytes,
                    compression_type_stats=report.compression_type_stats,
                    warning=report.warning,
                    error=error,
                    exit_code=exit_code,
                    scan_method=ScanMethod.COMPSIZE,
                    files_scanned=report.files_scanned,
                    compression_status=report.status_for_scan(complete=False),
                )
            )
        return _CompsizeAttempt(
            ScanResult(
                path=path,
                state=ScanState.COMPLETE,
                disk_usage_bytes=report.disk_usage_bytes,
                uncompressed_bytes=report.uncompressed_bytes,
                referenced_bytes=report.referenced_bytes,
                compression_type_stats=report.compression_type_stats,
                warning=report.warning,
                exit_code=exit_code,
                scan_method=ScanMethod.COMPSIZE,
                files_scanned=report.files_scanned,
                compression_status=report.status_for_scan(complete=True),
            )
        )

    @staticmethod
    def _has_permission_error(diagnostic: str) -> bool:
        """Return whether a compsize diagnostic reports a permission denial."""

        normalized = diagnostic.casefold()
        return (
            "operation not permitted" in normalized or "permission denied" in normalized
        )

    @staticmethod
    def _is_sudo_failure(diagnostic: str) -> bool:
        """Recognize messages emitted by sudo before it runs compsize."""

        normalized = diagnostic.lstrip().casefold()
        return normalized.startswith("sudo:") or "not allowed to execute" in normalized

    async def close(self) -> None:
        """Terminate all subprocesses owned by this runner."""

        processes = tuple(self._processes)
        if processes:
            await asyncio.gather(
                *(self._terminate_process(process) for process in processes),
                return_exceptions=True,
            )
        await self.fallback_runner.close()

    @staticmethod
    async def _terminate_process(process: asyncio.subprocess.Process) -> None:
        """Terminate a process and drain its pipes."""

        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.communicate(), timeout=1.0)
        except TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.communicate()
