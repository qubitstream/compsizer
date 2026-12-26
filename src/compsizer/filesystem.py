# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Directory listing and filesystem detection."""

from __future__ import annotations

import os
import re
from pathlib import Path

from compsizer.models import (
    DirectoryEntry,
    DirectoryListing,
    EntryKind,
    absolute_child_path,
    path_key,
)
from compsizer.windows import _scandir_path


class FilesystemDetector:
    """Read filesystem types from Linux mount information."""

    @staticmethod
    def read_mountinfo() -> str | None:
        """Read the current process mount table when it is available."""

        try:
            return Path("/proc/self/mountinfo").read_text(
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            return None

    @staticmethod
    def filesystem_type_for_path(path: Path) -> str | None:
        """Return the mounted filesystem type for a path, when available."""

        mountinfo = FilesystemDetector.read_mountinfo()
        if mountinfo is None:
            return None
        return FilesystemDetector.filesystem_type(path, mountinfo)

    @staticmethod
    def filesystem_type(path: Path, mountinfo: str) -> str | None:
        """Return the filesystem type mounted at ``path``, if it is known."""

        best_mount: tuple[int, int, str] | None = None
        for line in mountinfo.splitlines():
            mount_fields, separator, filesystem_fields = line.partition(" - ")
            if not separator:
                continue
            mount_tokens = mount_fields.split()
            filesystem_tokens = filesystem_fields.split()
            if len(mount_tokens) < 5 or not filesystem_tokens:
                continue
            try:
                mount_id = int(mount_tokens[0])
            except ValueError:
                continue
            mountpoint_text = re.sub(
                r"\\([0-7]{3})",
                lambda match: chr(int(match.group(1), 8)),
                mount_tokens[4],
            )
            mountpoint = Path(mountpoint_text)
            try:
                path.relative_to(mountpoint)
            except ValueError:
                continue
            candidate = (len(mountpoint.parts), mount_id, filesystem_tokens[0])
            if best_mount is None or candidate[:2] > best_mount[:2]:
                best_mount = candidate
        return best_mount[2] if best_mount is not None else None


def enumerate_directories(path: Path) -> DirectoryListing:
    """Enumerate direct child files and directories without following links.

    On Windows, directory symlinks are listed so users can browse them. The
    scan runner still treats each reparse point as a scan boundary. This
    function is suitable for a worker thread so a slow filesystem cannot block
    the Textual event loop.
    """

    entries: list[DirectoryEntry] = []
    warnings: list[str] = []
    try:
        with os.scandir(_scandir_path(path)) as directory:
            for entry in directory:
                try:
                    is_directory = entry.is_dir(follow_symlinks=False)
                    if not is_directory and os.name == "nt" and entry.is_symlink():
                        is_directory = entry.is_dir()
                    is_file = entry.is_file(follow_symlinks=False)
                    if not is_directory and not is_file:
                        continue
                    logical_size: int | None = None
                    file_identity: tuple[int, int, int, int] | None = None
                    if is_file:
                        try:
                            metadata = entry.stat(follow_symlinks=False)
                            logical_size = metadata.st_size
                            file_identity = (
                                metadata.st_dev,
                                metadata.st_ino,
                                metadata.st_mtime_ns,
                                metadata.st_ctime_ns,
                            )
                        except OSError as exc:
                            warnings.append(
                                f"Could not read size for {entry.name!r}: {exc}"
                            )
                    entries.append(
                        DirectoryEntry(
                            path=absolute_child_path(path, entry.name),
                            name=entry.name,
                            kind=(
                                EntryKind.DIRECTORY if is_directory else EntryKind.FILE
                            ),
                            logical_size=logical_size,
                            file_identity=file_identity,
                        )
                    )
                except OSError as exc:
                    warnings.append(f"Could not inspect {entry.name!r}: {exc}")
    except OSError as exc:
        return DirectoryListing(
            path=path,
            error=f"Cannot read directory {path}: {exc}",
        )

    entries.sort(
        key=lambda item: (
            item.kind is EntryKind.FILE,
            item.name.casefold(),
            item.name,
            path_key(item.path),
        )
    )
    return DirectoryListing(
        path=path,
        entries=tuple(entries),
        warning="; ".join(warnings) if warnings else None,
    )
