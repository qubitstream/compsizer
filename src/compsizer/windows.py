# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Windows metadata API and NTFS scans."""

from __future__ import annotations

import asyncio
import ctypes
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from compsizer.models import (
    DEFAULT_CONCURRENCY,
    CompressionStatus,
    ScanMethod,
    ScanResult,
    ScanState,
    diagnostic_text,
)

FILE_ATTRIBUTE_DIRECTORY = 0x0010


FILE_ATTRIBUTE_SPARSE_FILE = 0x0200


FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


FILE_ATTRIBUTE_COMPRESSED = 0x0800


FILE_READ_ATTRIBUTES = 0x0080


FILE_SHARE_READ = 0x00000001


FILE_SHARE_WRITE = 0x00000002


FILE_SHARE_DELETE = 0x00000004


OPEN_EXISTING = 3


FILE_FLAG_BACKUP_SEMANTICS = 0x02000000


FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


FILE_INFO_CLASS_BASIC = 0


FILE_INFO_CLASS_STANDARD = 1


FILE_INFO_CLASS_ID = 18


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation_time", ctypes.c_longlong),
        ("last_access_time", ctypes.c_longlong),
        ("last_write_time", ctypes.c_longlong),
        ("change_time", ctypes.c_longlong),
        ("attributes", ctypes.c_uint32),
    ]


class _FileStandardInfo(ctypes.Structure):
    _fields_ = [
        ("allocation_size", ctypes.c_longlong),
        ("end_of_file", ctypes.c_longlong),
        ("number_of_links", ctypes.c_uint32),
        ("delete_pending", ctypes.c_ubyte),
        ("directory", ctypes.c_ubyte),
    ]


class _FileIdInfo(ctypes.Structure):
    _fields_ = [
        ("volume_serial_number", ctypes.c_uint64),
        ("file_id", ctypes.c_ubyte * 16),
    ]


@dataclass(frozen=True, slots=True)
class WindowsFileMetadata:
    """Represent the read-only metadata needed for an NTFS scan."""

    file_identity: tuple[int, bytes] | None
    logical_size: int
    allocated_size: int
    is_directory: bool
    is_reparse_point: bool
    is_compressed: bool
    is_sparse: bool


class WindowsMetadataProvider(Protocol):
    """Provide filesystem and file metadata for the Windows scan runner."""

    def filesystem_type(self, path: Path) -> str:
        """Return the filesystem name for the volume that contains ``path``."""

    def inspect_path(self, path: Path) -> WindowsFileMetadata:
        """Read one path's identity, sizes, and file attributes."""


class WindowsFileApi:
    """Read volume and file metadata through Windows Kernel32 APIs."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows file APIs are only available on Windows.")
        loader = getattr(ctypes, "WinDLL", None)
        if loader is None:
            raise OSError("This Python runtime does not provide Windows APIs.")

        self._kernel32: Any = loader("kernel32", use_last_error=True)
        self._bind(
            "GetVolumePathNameW",
            (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32),
            ctypes.c_int,
        )
        self._bind(
            "GetVolumeInformationW",
            (
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_wchar_p,
                ctypes.c_uint32,
            ),
            ctypes.c_int,
        )
        self._bind(
            "CreateFileW",
            (
                ctypes.c_wchar_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
            ),
            ctypes.c_void_p,
        )
        self._bind(
            "GetFileInformationByHandleEx",
            (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32),
            ctypes.c_int,
        )
        self._bind("CloseHandle", (ctypes.c_void_p,), ctypes.c_int)
        self._bind("GetLastError", (), ctypes.c_uint32)

    def _bind(self, name: str, argtypes: tuple[Any, ...], restype: Any) -> None:
        """Set the ctypes signature for one Kernel32 function."""

        function = getattr(self._kernel32, name)
        function.argtypes = argtypes
        function.restype = restype

    def filesystem_type(self, path: Path) -> str:
        """Return the filesystem name for the volume that contains ``path``."""

        volume_path = ctypes.create_unicode_buffer(32768)
        if not self._kernel32.GetVolumePathNameW(
            self._extended_path(path), volume_path, len(volume_path)
        ):
            raise self._last_error(f"Cannot identify the volume for {path}")

        volume_label = ctypes.create_unicode_buffer(261)
        filesystem_name = ctypes.create_unicode_buffer(64)
        volume_serial = ctypes.c_uint32()
        maximum_component_length = ctypes.c_uint32()
        filesystem_flags = ctypes.c_uint32()
        if not self._kernel32.GetVolumeInformationW(
            volume_path.value,
            volume_label,
            len(volume_label),
            ctypes.byref(volume_serial),
            ctypes.byref(maximum_component_length),
            ctypes.byref(filesystem_flags),
            filesystem_name,
            len(filesystem_name),
        ):
            raise self._last_error(f"Cannot read filesystem information for {path}")
        return filesystem_name.value

    def inspect_path(self, path: Path) -> WindowsFileMetadata:
        """Read path metadata without opening file contents."""

        invalid_handle = ctypes.c_void_p(-1).value
        handle = self._kernel32.CreateFileW(
            self._extended_path(path),
            FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle is None or handle == invalid_handle:
            raise self._last_error(f"Cannot inspect {path}")

        try:
            basic_info = self._query_file_info(
                handle,
                FILE_INFO_CLASS_BASIC,
                _FileBasicInfo(),
            )
            attributes = basic_info.attributes
            is_directory = bool(attributes & FILE_ATTRIBUTE_DIRECTORY)
            is_reparse_point = bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT)
            is_compressed = bool(attributes & FILE_ATTRIBUTE_COMPRESSED)
            is_sparse = bool(attributes & FILE_ATTRIBUTE_SPARSE_FILE)
            if is_directory or is_reparse_point:
                return WindowsFileMetadata(
                    file_identity=None,
                    logical_size=0,
                    allocated_size=0,
                    is_directory=is_directory,
                    is_reparse_point=is_reparse_point,
                    is_compressed=is_compressed,
                    is_sparse=is_sparse,
                )

            standard_info = self._query_file_info(
                handle,
                FILE_INFO_CLASS_STANDARD,
                _FileStandardInfo(),
            )
            id_info = self._query_file_info(
                handle,
                FILE_INFO_CLASS_ID,
                _FileIdInfo(),
            )
            if standard_info.end_of_file < 0 or standard_info.allocation_size < 0:
                raise OSError(f"Windows returned an invalid size for {path}")
            identity = (
                int(id_info.volume_serial_number),
                bytes(id_info.file_id),
            )
            return WindowsFileMetadata(
                file_identity=identity,
                logical_size=int(standard_info.end_of_file),
                allocated_size=int(standard_info.allocation_size),
                is_directory=False,
                is_reparse_point=False,
                is_compressed=is_compressed,
                is_sparse=is_sparse,
            )
        finally:
            self._kernel32.CloseHandle(handle)

    def _query_file_info(self, handle: int, info_class: int, info: Any) -> Any:
        """Read one documented file-information class from an open handle."""

        if not self._kernel32.GetFileInformationByHandleEx(
            handle, info_class, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise self._last_error("Cannot read file metadata")
        return info

    def _last_error(self, operation: str) -> OSError:
        """Create an error that includes the Windows API error code."""

        error_code = int(self._kernel32.GetLastError())
        return OSError(f"{operation} (Windows error {error_code})")

    @staticmethod
    def _extended_path(path: Path) -> str:
        """Prepare a path for Unicode Win32 calls, including long paths."""

        absolute_path = os.path.abspath(os.fspath(path))
        if absolute_path.startswith("\\\\?\\"):
            return absolute_path
        if absolute_path.startswith("\\\\"):
            return f"\\\\?\\UNC\\{absolute_path[2:]}"
        return f"\\\\?\\{absolute_path}"


def _scandir_path(path: Path) -> str:
    """Return a path that supports long-path directory enumeration on Windows."""

    if os.name == "nt":
        return WindowsFileApi._extended_path(path)
    return os.fspath(path)


class WindowsScanRunner:
    """Measure NTFS files and directories on bounded worker threads."""

    def __init__(
        self,
        file_api: WindowsMetadataProvider | None = None,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        if concurrency < 1:
            raise ValueError("Scan concurrency must be at least one.")
        self.file_api = file_api if file_api is not None else WindowsFileApi()
        self._scan_slots = asyncio.Semaphore(concurrency)
        self._cancellation_events: set[threading.Event] = set()
        self._worker_tasks: set[asyncio.Task[ScanResult]] = set()

    async def scan(self, path: Path) -> ScanResult:
        """Select metrics by volume and scan an NTFS directory."""

        return await self._run_worker(path, self._scan)

    async def scan_file(self, path: Path) -> ScanResult:
        """Read one NTFS file's sizes and compression attributes."""

        return await self._run_worker(path, self._scan_file)

    async def _run_worker(
        self,
        path: Path,
        operation: Callable[[Path, threading.Event], ScanResult],
    ) -> ScanResult:
        """Run one metadata operation in a bounded, cancellable worker."""

        await self._scan_slots.acquire()
        cancellation = threading.Event()
        self._cancellation_events.add(cancellation)
        worker = asyncio.create_task(asyncio.to_thread(operation, path, cancellation))
        self._worker_tasks.add(worker)
        worker.add_done_callback(
            lambda completed: self._scan_finished(completed, cancellation)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancellation.set()
            raise

    def _scan_finished(
        self,
        worker: asyncio.Task[ScanResult],
        cancellation: threading.Event,
    ) -> None:
        """Release one scan slot when its worker thread has stopped."""

        self._worker_tasks.discard(worker)
        self._cancellation_events.discard(cancellation)
        self._scan_slots.release()

    def _scan(self, path: Path, cancellation: threading.Event) -> ScanResult:
        """Detect one volume and return its NTFS scan or unsupported status."""

        if cancellation.is_set():
            return ScanResult.error_result(path, "The scan was canceled.")

        try:
            root_metadata = self.file_api.inspect_path(path)
        except OSError as exc:
            return ScanResult.error_result(path, f"Could not inspect {path}: {exc}")
        if not root_metadata.is_directory:
            return ScanResult.error_result(
                path, f"Scan target is not a directory: {path}"
            )
        if cancellation.is_set():
            return ScanResult.error_result(path, "The scan was canceled.")
        if root_metadata.is_reparse_point:
            return ScanResult(
                path=path,
                state=ScanState.UNAVAILABLE,
                warning=(
                    "Skipped this directory reparse point. "
                    "Open it to browse its target."
                ),
                is_reparse_point=True,
            )

        try:
            filesystem_type = self.file_api.filesystem_type(path)
        except OSError as exc:
            return ScanResult.error_result(
                path,
                f"Could not identify the filesystem for {path}: {exc}",
            )
        if filesystem_type.casefold() != "ntfs":
            filesystem_label = filesystem_type or "an unknown filesystem"
            return ScanResult(
                path=path,
                state=ScanState.UNAVAILABLE,
                warning=f"Size measurements are unavailable on {filesystem_label}.",
                filesystem_type=filesystem_type,
            )
        if cancellation.is_set():
            return replace(
                ScanResult.error_result(path, "The scan was canceled."),
                filesystem_type=filesystem_type,
                scan_method=ScanMethod.NTFS_METADATA,
            )

        return replace(
            self._scan_ntfs(path, cancellation),
            filesystem_type=filesystem_type,
            scan_method=ScanMethod.NTFS_METADATA,
        )

    def _scan_file(self, path: Path, cancellation: threading.Event) -> ScanResult:
        """Read one file's NTFS sizes and attributes without reading its data."""

        if cancellation.is_set():
            return ScanResult.error_result(path, "The file scan was canceled.")
        try:
            metadata = self.file_api.inspect_path(path)
        except OSError as exc:
            return ScanResult.error_result(path, f"Could not inspect {path}: {exc}")
        if metadata.is_reparse_point:
            return ScanResult(
                path=path,
                state=ScanState.UNAVAILABLE,
                warning="Skipped this file reparse point.",
                is_reparse_point=True,
            )
        if metadata.is_directory:
            return ScanResult.error_result(
                path, f"File scan target is not a file: {path}"
            )
        if metadata.file_identity is None:
            return ScanResult.error_result(
                path, f"Windows did not return a file identity for {path}"
            )
        if cancellation.is_set():
            return ScanResult.error_result(path, "The file scan was canceled.")
        try:
            filesystem_type = self.file_api.filesystem_type(path)
        except OSError as exc:
            return ScanResult.error_result(
                path, f"Could not identify the filesystem for {path}: {exc}"
            )
        if filesystem_type.casefold() != "ntfs":
            filesystem_label = filesystem_type or "an unknown filesystem"
            return ScanResult(
                path=path,
                state=ScanState.UNAVAILABLE,
                warning=(
                    f"Per-file measurements are unavailable on {filesystem_label}."
                ),
                filesystem_type=filesystem_type,
            )
        if cancellation.is_set():
            return ScanResult.error_result(path, "The file scan was canceled.")
        try:
            verified_metadata = self.file_api.inspect_path(path)
        except OSError as exc:
            return replace(
                ScanResult.error_result(
                    path, f"Could not verify file after scanning: {exc}"
                ),
                is_ntfs=True,
                filesystem_type=filesystem_type,
                scan_method=ScanMethod.NTFS_METADATA,
            )
        if verified_metadata != metadata:
            return replace(
                ScanResult.error_result(
                    path,
                    "File changed during measurement; refresh to scan it again.",
                ),
                is_ntfs=True,
                filesystem_type=filesystem_type,
                scan_method=ScanMethod.NTFS_METADATA,
            )
        if cancellation.is_set():
            return ScanResult.error_result(path, "The file scan was canceled.")
        compression_status = (
            CompressionStatus.PRESENT
            if metadata.is_compressed
            else CompressionStatus.ABSENT
        )
        return ScanResult(
            path=path,
            state=ScanState.COMPLETE,
            disk_usage_bytes=metadata.allocated_size,
            uncompressed_bytes=metadata.logical_size,
            is_ntfs=True,
            ntfs_compressed_files=int(metadata.is_compressed),
            ntfs_sparse_files=int(metadata.is_sparse),
            filesystem_type=filesystem_type,
            scan_method=ScanMethod.NTFS_METADATA,
            compression_status=compression_status,
            files_scanned=1,
        )

    def _scan_ntfs(
        self,
        path: Path,
        cancellation: threading.Event,
    ) -> ScanResult:
        """Aggregate unique file sizes and attributes below one NTFS directory."""

        directories = [path]
        seen_files: set[tuple[int, bytes]] = set()
        logical_size = 0
        allocated_size = 0
        measured_files = 0
        compressed_files = 0
        sparse_files = 0
        skipped_reparse_points = 0
        failed_paths = 0
        diagnostics: list[str] = []

        while directories and not cancellation.is_set():
            directory_path = directories.pop()
            try:
                directory = os.scandir(_scandir_path(directory_path))
            except OSError as exc:
                failed_paths += 1
                self._add_diagnostic(diagnostics, directory_path, exc)
                continue

            with directory:
                try:
                    for entry in directory:
                        if cancellation.is_set():
                            break
                        entry_path = Path(entry.path)
                        try:
                            metadata = self.file_api.inspect_path(entry_path)
                        except OSError as exc:
                            failed_paths += 1
                            self._add_diagnostic(diagnostics, entry_path, exc)
                            continue

                        if metadata.is_reparse_point:
                            skipped_reparse_points += 1
                            continue
                        if metadata.is_directory:
                            directories.append(entry_path)
                            continue
                        if metadata.file_identity is None:
                            failed_paths += 1
                            self._add_diagnostic(
                                diagnostics,
                                entry_path,
                                OSError("Windows did not return a file identity"),
                            )
                            continue
                        if metadata.file_identity in seen_files:
                            continue

                        seen_files.add(metadata.file_identity)
                        measured_files += 1
                        logical_size += metadata.logical_size
                        allocated_size += metadata.allocated_size
                        if metadata.is_compressed:
                            compressed_files += 1
                        if metadata.is_sparse:
                            sparse_files += 1
                except OSError as exc:
                    failed_paths += 1
                    self._add_diagnostic(diagnostics, directory_path, exc)

        if cancellation.is_set():
            return ScanResult.error_result(path, "The NTFS scan was canceled.")

        warning_parts: list[str] = []
        if skipped_reparse_points:
            warning_parts.append(f"Skipped {skipped_reparse_points} reparse point(s).")
        error: str | None = None
        if failed_paths:
            error = (
                f"Could not inspect {failed_paths} path(s); NTFS totals are partial."
            )
            if diagnostics:
                error = diagnostic_text(f"{error} {'; '.join(diagnostics)}")

        statistics_available = failed_paths == 0 or measured_files > 0
        if compressed_files:
            compression_status = CompressionStatus.PRESENT
        elif failed_paths or skipped_reparse_points:
            compression_status = CompressionStatus.UNKNOWN
        else:
            compression_status = CompressionStatus.ABSENT
        return ScanResult(
            path=path,
            state=ScanState.ERROR if failed_paths else ScanState.COMPLETE,
            disk_usage_bytes=allocated_size if statistics_available else None,
            uncompressed_bytes=logical_size if statistics_available else None,
            warning=" ".join(warning_parts) or None,
            error=error,
            is_ntfs=True,
            ntfs_compressed_files=compressed_files if statistics_available else None,
            ntfs_sparse_files=sparse_files if statistics_available else None,
            compression_status=compression_status,
            files_scanned=measured_files,
        )

    @staticmethod
    def _add_diagnostic(
        diagnostics: list[str],
        path: Path,
        error: OSError,
    ) -> None:
        """Keep a bounded sample of failures from a partial tree scan."""

        if len(diagnostics) < 10:
            message = diagnostic_text(str(error)) or type(error).__name__
            diagnostics.append(diagnostic_text(f"{path}: {message}"))

    async def close(self) -> None:
        """Stop active filesystem walks and wait for their worker threads."""

        for cancellation in tuple(self._cancellation_events):
            cancellation.set()
        workers = tuple(self._worker_tasks)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
