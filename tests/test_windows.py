import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import BlockingWindowsFileApi, FakeWindowsFileApi

from compsizer.browser import BrowserModel, ResultCache
from compsizer.filesystem import enumerate_directories
from compsizer.models import (
    CompressionStatus,
    DirectoryEntry,
    DirectoryListing,
    DirectoryRecord,
    ScanJob,
    ScanMethod,
    ScanResult,
    ScanState,
)
from compsizer.rendering import BarScales
from compsizer.widgets import (
    FLAGS_COLUMN_WIDTH,
    NAME_COLUMN_WIDTH,
    RATIO_COLUMN_WIDTH,
    SIZE_COLUMN_WIDTH,
    TYPE_COLUMN_WIDTH,
    DirectoryColumnHeader,
    DirectoryRow,
)
from compsizer.windows import (
    WindowsFileApi,
    WindowsFileMetadata,
    WindowsScanRunner,
    _scandir_path,
)


class WindowsScanTests(unittest.IsolatedAsyncioTestCase):
    """Test NTFS metric aggregation and filesystem-based scanner selection."""

    def test_scandir_path_uses_extended_path_on_windows(self) -> None:
        path = Path("C:/long/tree")
        extended_path = "\\\\?\\C:\\long\\tree"

        with (
            patch("compsizer.windows.os.name", "nt"),
            patch.object(
                WindowsFileApi,
                "_extended_path",
                return_value=extended_path,
            ) as extend_path,
        ):
            result = _scandir_path(path)

        self.assertEqual(result, extended_path)
        extend_path.assert_called_once_with(path)

    @staticmethod
    def _metadata(
        identity: tuple[int, bytes] | None,
        logical: int = 0,
        allocated: int = 0,
        *,
        directory: bool = False,
        reparse: bool = False,
        compressed: bool = False,
        sparse: bool = False,
    ) -> WindowsFileMetadata:
        """Build one fake file-information record."""

        return WindowsFileMetadata(
            file_identity=identity,
            logical_size=logical,
            allocated_size=allocated,
            is_directory=directory,
            is_reparse_point=reparse,
            is_compressed=compressed,
            is_sparse=sparse,
        )

    async def test_ntfs_file_scan_reports_sizes_and_attributes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "payload.bin"
            path.write_bytes(b"fixture")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    path.name: self._metadata(
                        (1, b"payload-id"),
                        4096,
                        2048,
                        compressed=True,
                        sparse=True,
                    )
                },
            )
            runner = WindowsScanRunner(api)

            result = await runner.scan_file(path)

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.disk_usage_bytes, 2048)
            self.assertEqual(result.uncompressed_bytes, 4096)
            self.assertTrue(result.is_ntfs)
            self.assertEqual(result.filesystem_type, "NTFS")
            self.assertIs(result.scan_method, ScanMethod.NTFS_METADATA)
            self.assertEqual(result.ntfs_compressed_files, 1)
            self.assertEqual(result.ntfs_sparse_files, 1)
            self.assertEqual(result.files_scanned, 1)
            self.assertIs(result.compression_status, CompressionStatus.PRESENT)
            self.assertEqual(result.ratio, 0.5)
            await runner.close()

    async def test_ntfs_file_scan_rejects_changes_during_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "payload.bin"
            path.write_bytes(b"fixture")
            initial_metadata = self._metadata(
                (1, b"payload-id"),
                4096,
                2048,
                compressed=True,
            )
            replacement_metadata = self._metadata(
                (1, b"replacement-id"),
                4096,
                2048,
                compressed=True,
            )

            class ChangingWindowsFileApi(FakeWindowsFileApi):
                """Report a replacement file on the verification read."""

                def inspect_path(self, file_path: Path) -> WindowsFileMetadata:
                    metadata = super().inspect_path(file_path)
                    if len(self.inspected_names) == 2:
                        return replacement_metadata
                    return metadata

            api = ChangingWindowsFileApi("NTFS", {path.name: initial_metadata})
            runner = WindowsScanRunner(api)

            result = await runner.scan_file(path)

            self.assertIs(result.state, ScanState.ERROR)
            self.assertIn("File changed during measurement", result.error or "")
            await runner.close()

    async def test_ntfs_file_scan_skips_reparse_points(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "link.bin"
            path.write_bytes(b"fixture")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    path.name: self._metadata(
                        None,
                        reparse=True,
                    )
                },
            )
            runner = WindowsScanRunner(api)

            result = await runner.scan_file(path)

            self.assertIs(result.state, ScanState.UNAVAILABLE)
            self.assertTrue(result.is_reparse_point)
            self.assertEqual(api.filesystem_paths, [])
            await runner.close()

    async def test_ntfs_scan_reports_size_compression_and_sparse_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            nested = root / "nested"
            nested.mkdir()
            junction = root / "junction"
            junction.mkdir()
            for path in (
                root / "compressed.bin",
                root / "compressed-hardlink.bin",
                root / "plain.bin",
                root / "sparse.bin",
                nested / "nested.bin",
                junction / "must-not-scan.bin",
            ):
                path.write_bytes(b"metadata fixture")

            shared_identity = (1, b"compressed-file-id")
            metadata = {
                "compressed.bin": self._metadata(
                    shared_identity,
                    1000,
                    300,
                    compressed=True,
                ),
                "compressed-hardlink.bin": self._metadata(
                    shared_identity,
                    1000,
                    300,
                    compressed=True,
                ),
                "plain.bin": self._metadata((1, b"plain-file-id"), 500, 512),
                "sparse.bin": self._metadata(
                    (1, b"sparse-file-id"),
                    10000,
                    4000,
                    sparse=True,
                ),
                "nested": self._metadata(
                    None,
                    directory=True,
                ),
                "nested.bin": self._metadata((1, b"nested-file-id"), 200, 256),
                "junction": self._metadata(
                    None,
                    directory=True,
                    reparse=True,
                ),
                "must-not-scan.bin": self._metadata((1, b"outside-file-id"), 900, 1024),
            }
            api = FakeWindowsFileApi("NTFS", metadata)
            runner = WindowsScanRunner(api)

            result = await runner.scan(root)

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.uncompressed_bytes, 11700)
            self.assertEqual(result.disk_usage_bytes, 5068)
            self.assertTrue(result.is_ntfs)
            self.assertEqual(result.filesystem_type, "NTFS")
            self.assertIs(result.scan_method, ScanMethod.NTFS_METADATA)
            self.assertEqual(result.ntfs_compressed_files, 1)
            self.assertEqual(result.ntfs_sparse_files, 1)
            self.assertEqual(result.files_scanned, 4)
            self.assertIs(result.compression_status, CompressionStatus.PRESENT)
            self.assertAlmostEqual(result.ratio or 0.0, 5068 / 11700)
            self.assertIn("Skipped 1 reparse point", result.warning or "")
            self.assertNotIn("must-not-scan.bin", api.inspected_names)

            record = DirectoryRecord(DirectoryEntry(root, root.name), result, 0)
            row = DirectoryRow(record, BarScales.from_records([record]))
            self.assertEqual(row.render().plain[-FLAGS_COLUMN_WIDTH:].strip(), "CS")
            self.assertIn("NTFS-compressed files: 1", str(row.tooltip))

            header = DirectoryColumnHeader("Stored/Logical", "Logical Size")
            header_text = header.text_for_width(120).plain
            graph_width = (
                120
                - NAME_COLUMN_WIDTH
                - TYPE_COLUMN_WIDTH
                - RATIO_COLUMN_WIDTH
                - SIZE_COLUMN_WIDTH
                - FLAGS_COLUMN_WIDTH
                - 5
            )
            ratio_start = (
                NAME_COLUMN_WIDTH + 1 + TYPE_COLUMN_WIDTH + 1 + graph_width + 1
            )
            size_start = ratio_start + RATIO_COLUMN_WIDTH + 1
            flags_start = size_start + SIZE_COLUMN_WIDTH + 1
            self.assertEqual(header_text.index("Stored/Logical"), ratio_start)
            self.assertEqual(
                header_text.index("Logical Size") + len("Logical Size"),
                size_start + SIZE_COLUMN_WIDTH,
            )
            self.assertEqual(header_text.index("Flags"), flags_start)
            await runner.close()

    async def test_ntfs_empty_tree_is_known_to_have_no_compressed_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            runner = WindowsScanRunner(FakeWindowsFileApi("NTFS", {}))

            result = await runner.scan(root)

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertIs(result.compression_status, CompressionStatus.ABSENT)
            self.assertEqual(result.files_scanned, 0)
            await runner.close()

    async def test_skipped_reparse_subtree_keeps_compression_status_unknown(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            junction = root / "junction"
            junction.mkdir()
            hidden_file = junction / "hidden-compressed.bin"
            hidden_file.write_bytes(b"not traversed")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    "junction": self._metadata(
                        None,
                        directory=True,
                        reparse=True,
                    ),
                    "hidden-compressed.bin": self._metadata(
                        (5, b"hidden-file"),
                        100,
                        50,
                        compressed=True,
                    ),
                },
            )
            runner = WindowsScanRunner(api)

            result = await runner.scan(root)

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertIs(result.compression_status, CompressionStatus.UNKNOWN)
            self.assertNotIn("hidden-compressed.bin", api.inspected_names)
            record = DirectoryRecord(DirectoryEntry(root, root.name), result, 0)
            row = DirectoryRow(record, BarScales.from_records([record]))
            self.assertEqual(row.render().plain[-FLAGS_COLUMN_WIDTH:].strip(), "?")
            await runner.close()

    async def test_non_ntfs_volume_is_browsable_without_scan_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            api = FakeWindowsFileApi("exFAT", {})
            runner = WindowsScanRunner(api)

            result = await runner.scan(child)

            self.assertIs(result.state, ScanState.UNAVAILABLE)
            self.assertIsNone(result.disk_usage_bytes)
            self.assertIn("exFAT", result.warning or "")
            self.assertEqual(result.filesystem_type, "exFAT")
            self.assertIsNone(result.scan_method)
            self.assertIs(result.compression_status, CompressionStatus.UNKNOWN)
            self.assertEqual(api.inspected_names, [])

            model = BrowserModel(root, ResultCache())
            view_id = model.begin_view(root)
            model.set_listing(
                view_id,
                DirectoryListing(root, (DirectoryEntry(child, child.name),)),
            )
            model.apply_scan_update(ScanJob(1, child, view_id, 0), result)
            self.assertEqual(model.state_counts[ScanState.UNAVAILABLE], 1)
            self.assertEqual(model.requests_for_missing_results(), [])

            record = DirectoryRecord(DirectoryEntry(child, child.name), result, 0)
            row = DirectoryRow(record, BarScales.from_records([record]))
            self.assertIn("—", row.render().plain)
            self.assertEqual(row.render().plain[-FLAGS_COLUMN_WIDTH:].strip(), "?")
            await runner.close()

    async def test_deleted_non_ntfs_directory_returns_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "deleted-child"
            child.mkdir()
            child.rmdir()
            api = FakeWindowsFileApi("exFAT", {})
            runner = WindowsScanRunner(api)

            result = await runner.scan(child)

            self.assertIs(result.state, ScanState.ERROR)
            self.assertIn("Could not inspect", result.error or "")
            self.assertEqual(api.filesystem_paths, [])
            await runner.close()

    async def test_reparse_root_is_skipped_but_remains_browsable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            mount = root / "mounted-volume"
            mount.mkdir()
            child = mount / "child"
            child.mkdir()
            (child / "payload.bin").write_bytes(b"outside tree")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    "mounted-volume": self._metadata(
                        None,
                        directory=True,
                        reparse=True,
                    ),
                    "payload.bin": self._metadata((4, b"payload-id"), 12, 8),
                },
            )
            runner = WindowsScanRunner(api)

            result = await runner.scan(mount)

            self.assertIs(result.state, ScanState.UNAVAILABLE)
            self.assertIn("reparse point", result.warning or "")
            self.assertTrue(result.is_reparse_point)
            self.assertIsNone(result.filesystem_type)
            self.assertIs(result.compression_status, CompressionStatus.UNKNOWN)
            self.assertEqual(api.inspected_names, ["mounted-volume"])
            self.assertEqual(api.filesystem_paths, [])

            listing = enumerate_directories(mount)
            self.assertEqual([entry.path for entry in listing.entries], [child])

            child_result = await runner.scan(child)

            self.assertIs(child_result.state, ScanState.COMPLETE)
            self.assertEqual(child_result.uncompressed_bytes, 12)
            self.assertEqual(child_result.disk_usage_bytes, 8)
            self.assertEqual(child_result.filesystem_type, "NTFS")
            self.assertIs(child_result.scan_method, ScanMethod.NTFS_METADATA)
            self.assertEqual(child_result.files_scanned, 1)
            self.assertEqual(api.filesystem_paths, [child])
            await runner.close()

    async def test_ntfs_permission_errors_keep_partial_totals_and_continue(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "readable.bin").write_bytes(b"readable")
            (root / "denied.bin").write_bytes(b"denied")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    "readable.bin": self._metadata((2, b"readable-id"), 80, 64),
                },
                {"denied.bin"},
            )
            runner = WindowsScanRunner(api)

            result = await runner.scan(root)

            self.assertIs(result.state, ScanState.ERROR)
            self.assertTrue(result.has_statistics)
            self.assertEqual(result.disk_usage_bytes, 64)
            self.assertEqual(result.uncompressed_bytes, 80)
            self.assertIs(result.compression_status, CompressionStatus.UNKNOWN)
            self.assertEqual(result.files_scanned, 1)
            self.assertIn("denied.bin", result.error or "")
            self.assertCountEqual(api.inspected_names, ["readable.bin", "denied.bin"])
            await runner.close()

    async def test_fully_failed_ntfs_scan_does_not_report_zero_file_counts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "denied.bin").write_bytes(b"denied")
            api = FakeWindowsFileApi("NTFS", {}, {"denied.bin"})
            runner = WindowsScanRunner(api)

            result = await runner.scan(root)

            self.assertIs(result.state, ScanState.ERROR)
            self.assertIsNone(result.disk_usage_bytes)
            self.assertIsNone(result.uncompressed_bytes)
            self.assertIsNone(result.ntfs_compressed_files)
            self.assertIsNone(result.ntfs_sparse_files)
            self.assertIsNone(result.ntfs_summary)
            self.assertIs(result.compression_status, CompressionStatus.UNKNOWN)
            await runner.close()

    async def test_cancelled_thread_keeps_its_scan_slot_until_it_stops(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            first_path = root / "first"
            second_path = root / "second"
            first_path.mkdir()
            second_path.mkdir()
            (first_path / "payload.bin").write_bytes(b"first")
            (second_path / "payload.bin").write_bytes(b"second")
            api = BlockingWindowsFileApi()
            runner = WindowsScanRunner(api, concurrency=1)
            first_scan = asyncio.create_task(runner.scan(first_path))
            second_scan: asyncio.Task[ScanResult] | None = None

            try:
                self.assertTrue(await asyncio.to_thread(api.started.wait, 1))
                first_scan.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first_scan

                second_scan = asyncio.create_task(runner.scan(second_path))
                await asyncio.sleep(0.05)
                self.assertEqual(api.inspect_count, 1)

                api.release.set()
                result = await asyncio.wait_for(second_scan, timeout=1)
                self.assertIs(result.state, ScanState.COMPLETE)
                self.assertEqual(api.inspect_count, 2)
            finally:
                api.release.set()
                for task in (first_scan, second_scan):
                    if task is not None and not task.done():
                        task.cancel()
                await asyncio.gather(
                    first_scan,
                    *(task for task in (second_scan,) if task is not None),
                    return_exceptions=True,
                )
                await runner.close()


@unittest.skipUnless(os.name == "nt", "Windows API integration test")
class WindowsApiTests(unittest.TestCase):
    """Smoke-test the native metadata wrapper on an NTFS volume."""

    def test_native_api_reads_ntfs_file_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            file_path = root / "metadata-only.txt"
            file_path.write_bytes(b"metadata")
            file_api = WindowsFileApi()
            if file_api.filesystem_type(root).casefold() != "ntfs":
                self.skipTest("The temporary directory is not on NTFS.")

            metadata = file_api.inspect_path(file_path)

            self.assertIsNotNone(metadata.file_identity)
            self.assertEqual(metadata.logical_size, len(b"metadata"))
            self.assertGreaterEqual(metadata.allocated_size, 0)
