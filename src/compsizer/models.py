# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Shared data types, protocols, and path helpers."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Protocol

DEFAULT_CONCURRENCY = 2


MAX_DIAGNOSTIC_LENGTH = 500


class InvalidInitialPathError(ValueError):
    """Report an invalid command-line directory path."""


class ScanState(Enum):
    """States reported for a directory compression scan."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "complete"
    ERROR = "error"
    UNAVAILABLE = "unavailable"


class ScanMethod(Enum):
    """Backends that can provide size measurements."""

    COMPSIZE = "compsize"
    DU = "du"
    NTFS_METADATA = "NTFS metadata"


class CompressionStatus(Enum):
    """Describe whether a scan found compressed data."""

    PRESENT = "found"
    ABSENT = "not found"
    UNKNOWN = "unknown"


class SortMode(Enum):
    """Available entry row sort criteria."""

    SIZE = "size"
    RATIO = "ratio"
    SAVINGS = "savings"
    NAME = "name"

    def toggled(self) -> SortMode:
        """Return the next user-facing sort criterion."""

        modes = (SortMode.SIZE, SortMode.RATIO, SortMode.SAVINGS, SortMode.NAME)
        return modes[(modes.index(self) + 1) % len(modes)]


class EntryKind(Enum):
    """Kinds of filesystem entries supported by the browser model."""

    DIRECTORY = "directory"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """Represent one filesystem entry in the current directory."""

    path: Path
    name: str
    kind: EntryKind = EntryKind.DIRECTORY
    logical_size: int | None = None
    file_identity: tuple[int, int, int, int] | None = None

    def matches_file_identity(self, metadata: os.stat_result) -> bool:
        """Compare fresh stat data with the identity captured at enumeration."""

        if self.file_identity is None:
            return False
        current_identity = (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        )
        return current_identity == self.file_identity


@dataclass(frozen=True, slots=True)
class DirectoryListing:
    """Represent the direct child directory listing for a path."""

    path: Path
    entries: tuple[DirectoryEntry, ...] = ()
    warning: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class PathSuggestionQuery:
    """Describe the parent directory and final segment in a path prompt."""

    parent_path: Path | None
    fragment: str
    prefix: str


@dataclass(frozen=True, slots=True)
class CompressionTypeStats:
    """Represent disk-usage and uncompressed bytes for one Btrfs data type."""

    type_name: str
    disk_usage_bytes: int
    uncompressed_bytes: int


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Represent one path's statistics, scan source, and diagnostics."""

    path: Path
    state: ScanState
    disk_usage_bytes: int | None = None
    uncompressed_bytes: int | None = None
    referenced_bytes: int | None = None
    warning: str | None = None
    error: str | None = None
    exit_code: int | None = None
    is_estimate: bool = False
    is_ntfs: bool = False
    ntfs_compressed_files: int | None = None
    ntfs_sparse_files: int | None = None
    filesystem_type: str | None = None
    scan_method: ScanMethod | None = None
    is_reparse_point: bool = False
    compression_status: CompressionStatus = CompressionStatus.UNKNOWN
    compression_type_stats: tuple[CompressionTypeStats, ...] = ()
    files_scanned: int | None = None

    @property
    def ratio(self) -> float | None:
        """Return the stored-to-logical ratio for exact results."""

        if (
            self.is_estimate
            or self.disk_usage_bytes is None
            or self.uncompressed_bytes in (None, 0)
        ):
            return None
        return self.disk_usage_bytes / self.uncompressed_bytes

    @property
    def ratio_fraction(self) -> Fraction | None:
        """Return the exact stored-to-logical ratio used for sorting."""

        if (
            self.is_estimate
            or self.disk_usage_bytes is None
            or self.uncompressed_bytes in (None, 0)
        ):
            return None
        return Fraction(self.disk_usage_bytes, self.uncompressed_bytes)

    @property
    def savings_bytes(self) -> int | None:
        """Return the logical-minus-stored byte difference for exact results."""

        if (
            self.is_estimate
            or self.disk_usage_bytes is None
            or self.uncompressed_bytes is None
        ):
            return None
        return self.uncompressed_bytes - self.disk_usage_bytes

    @property
    def has_statistics(self) -> bool:
        """Return whether byte statistics are present on the result."""

        return (
            self.disk_usage_bytes is not None
            and self.uncompressed_bytes is not None
            and (self.is_ntfs or self.referenced_bytes is not None)
        )

    @property
    def ntfs_summary(self) -> str | None:
        """Describe NTFS-compressed and sparse files in this directory."""

        if (
            not self.is_ntfs
            or self.disk_usage_bytes is None
            or self.uncompressed_bytes is None
            or self.ntfs_compressed_files is None
            or self.ntfs_sparse_files is None
        ):
            return None
        return (
            f"NTFS-compressed files: {self.ntfs_compressed_files}; "
            f"sparse files: {self.ntfs_sparse_files}."
        )

    @property
    def compression_types(self) -> tuple[str, ...]:
        """Return the distinct compression type labels reported by the scan."""

        return tuple(stats.type_name for stats in self.compression_type_stats)

    @classmethod
    def pending(cls, path: Path) -> ScanResult:
        """Create a pending result for ``path``."""

        return cls(path=path, state=ScanState.PENDING)

    @classmethod
    def running(cls, path: Path) -> ScanResult:
        """Create a running result for ``path``."""

        return cls(path=path, state=ScanState.RUNNING)

    @classmethod
    def error_result(
        cls,
        path: Path,
        message: str,
        *,
        exit_code: int | None = None,
        scan_method: ScanMethod | None = None,
    ) -> ScanResult:
        """Create an error result without hiding the failing path."""

        return cls(
            path=path,
            state=ScanState.ERROR,
            error=message,
            exit_code=exit_code,
            scan_method=scan_method,
        )

    @classmethod
    def unavailable_result(cls, path: Path, message: str) -> ScanResult:
        """Create a terminal result when the filesystem has no supported metrics."""

        return cls(path=path, state=ScanState.UNAVAILABLE, warning=message)


@dataclass(frozen=True, slots=True)
class DirectoryRecord:
    """Pair a directory entry with its current scan state."""

    entry: DirectoryEntry
    result: ScanResult
    ordinal: int


@dataclass(frozen=True, slots=True)
class ScanRequest:
    """Describe a directory that the scan manager should measure."""

    path: Path
    view_id: int
    priority: int


@dataclass(frozen=True, slots=True)
class ScanJob:
    """Identify one scheduled scan and the view that requested it."""

    request_id: int
    path: Path
    view_id: int
    priority: int


def path_key(path: Path) -> str:
    """Return a stable local identity for a normalized or absolute path."""

    return os.path.normcase(os.path.abspath(os.fspath(path)))


def normalize_initial_path(value: str | Path) -> Path:
    """Resolve and validate the initial directory path.

    :param value: User-supplied path.
    :returns: An absolute, resolved directory path.
    :raises InvalidInitialPathError: If the path cannot be resolved to a
        directory.
    """

    candidate = Path(value).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InvalidInitialPathError(
            f"Cannot resolve initial path {candidate}: {exc}"
        ) from exc
    if not resolved.is_dir():
        raise InvalidInitialPathError(f"Initial path is not a directory: {candidate}")
    return resolved


def absolute_child_path(parent: Path, name: str) -> Path:
    """Build an absolute child path without resolving symlinks."""

    return Path(os.path.abspath(os.path.join(os.fspath(parent), name)))


def path_suggestion_query(value: str, base_path: Path) -> PathSuggestionQuery:
    """Split an entered path into a directory to search and a name fragment.

    On Windows, both slash styles are recognized. Incomplete UNC server or
    share paths do not enumerate a server root; suggestions start inside an
    existing share.
    """

    separators = ("/", "\\") if os.name == "nt" else ("/",)
    separator_index = max(value.rfind(separator) for separator in separators)
    if separator_index >= 0 and value.endswith(separators):
        parent_text = value
        fragment = ""
        prefix = value
    elif separator_index < 0:
        parent_text = ""
        fragment = value
        prefix = ""
    elif separator_index == 0:
        parent_text = value[:1]
        fragment = value[1:]
        prefix = value[:1]
    else:
        parent_text = value[:separator_index]
        fragment = value[separator_index + 1 :]
        prefix = value[: separator_index + 1]

    if os.name == "nt" and value.startswith(("\\\\", "//")):
        unc_parent_text = value[:separator_index] if separator_index >= 0 else ""
        unc_components = tuple(
            part for part in re.split(r"[\\/]+", unc_parent_text.lstrip("\\/")) if part
        )
        if len(unc_components) < 2:
            return PathSuggestionQuery(None, fragment, prefix)

    parent_path = (
        base_path if not parent_text else absolute_child_path(base_path, parent_text)
    )
    return PathSuggestionQuery(parent_path, fragment, prefix)


def diagnostic_text(value: str, *, limit: int = MAX_DIAGNOSTIC_LENGTH) -> str:
    """Normalize and bound command diagnostics for display."""

    normalized = " ".join(line.strip() for line in value.splitlines() if line.strip())
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: limit - 1]}…"


class ScanRunner(Protocol):
    """Protocol implemented by asynchronous compression scanners."""

    async def scan(self, path: Path) -> ScanResult:
        """Scan one directory."""

    async def close(self) -> None:
        """Stop active scanner resources."""
