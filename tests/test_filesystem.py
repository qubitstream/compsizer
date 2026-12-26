import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from compsizer.browser import BrowserModel, ResultCache
from compsizer.filesystem import FilesystemDetector, enumerate_directories
from compsizer.models import (
    DirectoryEntry,
    DirectoryListing,
    EntryKind,
    InvalidInitialPathError,
    PathSuggestionQuery,
    ScanJob,
    ScanResult,
    ScanState,
    normalize_initial_path,
    path_suggestion_query,
)


class NavigationTests(unittest.TestCase):
    """Test path normalization and direct directory enumeration."""

    def test_enumeration_includes_files_and_handles_directory_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "real").mkdir()
            (root / ".hidden").mkdir()
            (root / "file").write_text("content", encoding="utf-8")
            try:
                os.symlink(root / "real", root / "linked")
            except OSError as exc:
                self.skipTest(f"Cannot create a symlink in this environment: {exc}")

            listing = enumerate_directories(root)

            expected_names = [".hidden", "real", "file"]
            if os.name == "nt":
                expected_names.insert(1, "linked")
            self.assertEqual([entry.name for entry in listing.entries], expected_names)
            file_entry = next(
                entry for entry in listing.entries if entry.name == "file"
            )
            self.assertIs(file_entry.kind, EntryKind.FILE)
            self.assertEqual(file_entry.logical_size, len("content"))

    def test_file_identity_validation_detects_metadata_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "file"
            path.write_text("content", encoding="utf-8")
            metadata = path.stat(follow_symlinks=False)
            identity = (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
            )
            entry = DirectoryEntry(
                path,
                path.name,
                EntryKind.FILE,
                metadata.st_size,
                identity,
            )
            changed_entry = DirectoryEntry(
                path,
                path.name,
                EntryKind.FILE,
                metadata.st_size,
                (
                    metadata.st_dev,
                    metadata.st_ino,
                    metadata.st_mtime_ns + 1,
                    metadata.st_ctime_ns,
                ),
            )

            self.assertTrue(entry.matches_file_identity(metadata))
            self.assertFalse(changed_entry.matches_file_identity(metadata))

    def test_windows_enumeration_keeps_volume_mount_directories_browsable(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            real_directory = MagicMock()
            real_directory.name = "real"
            real_directory.is_dir.return_value = True
            real_directory.is_file.return_value = False
            mounted_volume = MagicMock()
            mounted_volume.name = "mounted-volume"
            mounted_volume.is_dir.return_value = True
            mounted_volume.is_file.return_value = False
            scanner = MagicMock()
            scanner.__enter__.return_value = scanner
            scanner.__exit__.return_value = None
            scanner.__iter__.return_value = iter((real_directory, mounted_volume))

            with patch("compsizer.filesystem.os.scandir", return_value=scanner):
                listing = enumerate_directories(root)

            self.assertEqual(
                [entry.name for entry in listing.entries], ["mounted-volume", "real"]
            )

    def test_windows_enumeration_includes_directory_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            directory_symlink = MagicMock()
            directory_symlink.name = "directory-link"
            directory_symlink.is_dir.side_effect = (False, True)
            directory_symlink.is_symlink.return_value = True
            directory_symlink.is_file.return_value = False
            scanner = MagicMock()
            scanner.__enter__.return_value = scanner
            scanner.__exit__.return_value = None
            scanner.__iter__.return_value = iter((directory_symlink,))

            # Keep pathlib on the host path flavor while simulating Windows.
            with (
                patch("compsizer.filesystem.os.name", "nt"),
                patch("compsizer.models.Path", type(root)),
                patch(
                    "compsizer.filesystem._scandir_path", return_value=os.fspath(root)
                ),
                patch("compsizer.filesystem.os.scandir", return_value=scanner),
            ):
                listing = enumerate_directories(root)

            self.assertEqual(
                [entry.name for entry in listing.entries], ["directory-link"]
            )

    def test_filesystem_detection_uses_the_deepest_mount_and_decodes_paths(
        self,
    ) -> None:
        mountinfo = r"""22 1 8:1 / / rw,relatime - ext4 /dev/root rw
        23 22 0:45 / /mnt/archive rw,relatime - btrfs /dev/data rw
        24 23 8:2 / /mnt/archive/snapshots rw - ext4 /dev/snapshot rw
        25 22 8:3 / /mnt/space\040name rw - xfs /dev/space rw"""

        self.assertEqual(
            FilesystemDetector.filesystem_type(Path("/mnt/archive/photos"), mountinfo),
            "btrfs",
        )
        self.assertEqual(
            FilesystemDetector.filesystem_type(
                Path("/mnt/archive/snapshots/daily"),
                mountinfo,
            ),
            "ext4",
        )
        self.assertEqual(
            FilesystemDetector.filesystem_type(Path("/mnt/space name"), mountinfo),
            "xfs",
        )
        with patch.object(FilesystemDetector, "read_mountinfo", return_value=mountinfo):
            self.assertEqual(
                FilesystemDetector.filesystem_type_for_path(
                    Path("/mnt/archive/photos")
                ),
                "btrfs",
            )

    def test_normalizes_directories_and_rejects_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            file_path = root / "file"
            file_path.write_text("content", encoding="utf-8")

            self.assertEqual(normalize_initial_path(root / "."), root.resolve())
            with self.assertRaises(InvalidInitialPathError):
                normalize_initial_path(file_path)

    def test_path_suggestion_query_uses_the_final_path_segment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            parent = root / "projects"

            query = path_suggestion_query(str(parent / "ComP"), root)
            self.assertEqual(
                query,
                PathSuggestionQuery(parent, "ComP", f"{parent}{os.sep}"),
            )

            trailing_separator = path_suggestion_query(f"{parent}{os.sep}", root)
            self.assertEqual(trailing_separator.parent_path, parent)
            self.assertEqual(trailing_separator.fragment, "")
            self.assertEqual(trailing_separator.prefix, f"{parent}{os.sep}")

            relative_query = path_suggestion_query("projects/ComP", root)
            self.assertEqual(relative_query.parent_path, parent)
            self.assertEqual(relative_query.fragment, "ComP")
            self.assertEqual(relative_query.prefix, "projects/")

    @unittest.skipUnless(os.name == "nt", "UNC path parsing is Windows-specific")
    def test_path_suggestions_wait_until_unc_share_is_entered(self) -> None:
        query = path_suggestion_query(r"\\server\share", Path.cwd())
        self.assertIsNone(query.parent_path)
        self.assertEqual(query.fragment, "share")

        share_query = path_suggestion_query(r"\\server\share\folder", Path.cwd())
        self.assertIsNotNone(share_query.parent_path)
        self.assertEqual(share_query.fragment, "folder")

    def test_selection_stays_with_path_when_results_reorder(self) -> None:
        root = Path("/root")
        first = DirectoryEntry(root / "first", "first")
        second = DirectoryEntry(root / "second", "second")
        cache = ResultCache()
        model = BrowserModel(root, cache)
        view_id = model.begin_view(root)
        model.set_listing(view_id, DirectoryListing(root, (first, second)))
        self.assertEqual(model.state_counts[ScanState.PENDING], 2)
        model.select(second.path)

        model.apply_scan_update(
            ScanJob(1, second.path, view_id, 0),
            ScanResult(second.path, ScanState.COMPLETE, 20, 200, 200),
        )
        model.apply_scan_update(
            ScanJob(2, first.path, view_id, 1),
            ScanResult(first.path, ScanState.COMPLETE, 5, 50, 50),
        )

        self.assertEqual(model.sorted_records()[0].entry.path, second.path)
        self.assertEqual(model.selected_path, second.path)
        self.assertEqual(model.state_counts[ScanState.PENDING], 0)
        self.assertEqual(model.state_counts[ScanState.COMPLETE], 2)

    def test_refresh_invalidates_current_path_and_child_results(self) -> None:
        root = Path("/root/current")
        child = root / "child"
        cache = ResultCache()
        cache.put(ScanResult(root, ScanState.COMPLETE, 10, 20, 20))
        cache.put(ScanResult(child, ScanState.COMPLETE, 5, 10, 10))
        model = BrowserModel(root, cache)
        view_id = model.begin_view(root)
        model.set_listing(
            view_id,
            DirectoryListing(root, (DirectoryEntry(child, child.name),)),
        )

        model.begin_view(root, refresh=True)

        self.assertIsNone(cache.get(root))
        self.assertIsNone(cache.get(child))
