import asyncio
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fakes import ErrorRunner, FakeCompsizeRunner, FakeRunner, FakeWindowsFileApi
from textual.widgets import Input, ListView, Static, Tree

from compsizer.app import DIRECTORY_PAGE_SIZE, TREE_CHILD_LIMIT, CompsizerApp
from compsizer.compsize import CompsizeRunner, DuRunner
from compsizer.filesystem import enumerate_directories
from compsizer.models import (
    DEFAULT_CONCURRENCY,
    CompressionStatus,
    CompressionTypeStats,
    DirectoryEntry,
    DirectoryListing,
    DirectoryRecord,
    ScanJob,
    ScanMethod,
    ScanResult,
    ScanState,
    SortMode,
)
from compsizer.screens import ElevatedScanPrompt, GoToPathScreen, ScanDetailsScreen
from compsizer.widgets import FLAGS_COLUMN_WIDTH, DirectoryColumnHeader, DirectoryRow
from compsizer.windows import WindowsFileMetadata, WindowsScanRunner


class AppTests(unittest.IsolatedAsyncioTestCase):
    """Exercise immediate UI loading with a fake compression runner."""

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        """Create a temporary executable for the integrated privilege flow."""

        path.write_text(f"#!/bin/sh\n{content}", encoding="utf-8")
        path.chmod(0o755)

    async def test_navigation_renders_directories_before_scan_completion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "alpha").mkdir()
            (root / "beta").mkdir()
            (root / "alpha" / "nested").mkdir()
            app = CompsizerApp(root, runner=FakeRunner(delay=0.2))

            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause(0.05)
                self.assertEqual(
                    {record.entry.name for record in app.model.records.values()},
                    {"alpha", "beta"},
                )
                items_before = dict(app._row_items)
                directory_list = app.query_one("#directory-list", ListView)
                for _ in range(20):
                    if directory_list.index is not None:
                        break
                    await pilot.pause(0.01)
                self.assertIsNotNone(directory_list.index)
                await pilot.pause(0.3)
                self.assertEqual(
                    [record.entry.name for record in app.model.sorted_records()],
                    ["beta", "alpha"],
                )
                for key, item in items_before.items():
                    self.assertIs(app._row_items[key], item)
                await pilot.press("home")
                await pilot.pause(0.01)
                self.assertEqual(app.model.selected_path, root / "beta")
                self.assertEqual(directory_list.index, 0)
                await pilot.press("end")
                await pilot.pause(0.01)
                self.assertEqual(app.model.selected_path, root / "alpha")
                self.assertEqual(directory_list.index, 1)
                await pilot.press("enter")
                await pilot.pause(0.01)
                self.assertEqual(app.model.current_path, root / "alpha")
                self.assertIn(
                    "nested",
                    {record.entry.name for record in app.model.records.values()},
                )
                await pilot.press("backspace")

    async def test_go_to_path_filters_substrings_and_completes_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "Source"
            source.mkdir()
            (source / "Chris").mkdir()
            (source / "XhRising").mkdir()
            (source / "other").mkdir()
            app = CompsizerApp(root, runner=FakeRunner())
            enumerated_paths: list[Path] = []
            original_enumerator = enumerate_directories

            def count_enumeration(path: Path) -> DirectoryListing:
                enumerated_paths.append(path)
                return original_enumerator(path)

            with patch(
                "compsizer.screens.enumerate_directories",
                side_effect=count_enumeration,
            ):
                async with app.run_test(size=(110, 30)) as pilot:
                    await pilot.press("g")
                    self.assertIsInstance(app.screen, GoToPathScreen)
                    path_input = app.screen.query_one("#goto-path-input", Input)
                    path_input.value = str(source / "hRi")

                    list_view = app.screen.query_one("#path-suggestions", ListView)
                    for _ in range(100):
                        if len(list_view.children) == 2 and list_view.index == 0:
                            break
                        await pilot.pause(0.01)

                    self.assertEqual(
                        [item.entry.name for item in list_view.children],
                        ["Chris", "XhRising"],
                    )
                    self.assertEqual(list_view.index, 0)
                    self.assertEqual(list_view.highlighted_child.entry.name, "Chris")
                    self.assertEqual(enumerated_paths.count(source), 1)

                    path_input.value = str(source / "hri")
                    await pilot.pause(0.05)
                    self.assertEqual(enumerated_paths.count(source), 1)

                    await pilot.press("enter")
                    await pilot.pause(0.02)
                    self.assertIsInstance(app.screen, GoToPathScreen)
                    self.assertEqual(app.model.current_path, root)
                    error_text = app.screen.query_one(
                        "#path-prompt-error", Static
                    ).render()
                    self.assertIn("Not an accessible directory", str(error_text))
                    error_label = app.screen.query_one("#path-prompt-error", Static)
                    self.assertTrue(error_label.has_class("is-error"))

                    await pilot.press("down")
                    self.assertEqual(
                        list_view.highlighted_child.entry.name,
                        "XhRising",
                    )
                    await pilot.press("up")
                    self.assertEqual(list_view.highlighted_child.entry.name, "Chris")
                    await pilot.press("tab")
                    self.assertEqual(path_input.value, str(source / "Chris"))
                    await pilot.press("enter")
                    for _ in range(100):
                        if app.model.current_path == source / "Chris":
                            break
                        await pilot.pause(0.01)

                    self.assertEqual(app.model.current_path, source / "Chris")
                    self.assertNotIsInstance(app.screen, GoToPathScreen)

    async def test_go_to_path_escape_keeps_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "child").mkdir()
            app = CompsizerApp(root, runner=FakeRunner())

            async with app.run_test(size=(100, 25)) as pilot:
                await pilot.press("g")
                self.assertIsInstance(app.screen, GoToPathScreen)
                path_input = app.screen.query_one("#goto-path-input", Input)
                path_input.value = "hil"
                suggestions = app.screen.query_one("#path-suggestions", ListView)
                for _ in range(100):
                    if (
                        len(suggestions.children) == 1
                        and suggestions.children[0].entry.name == "child"
                        and suggestions.index == 0
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertEqual(len(suggestions.children), 1)
                self.assertEqual(suggestions.highlighted_child.entry.name, "child")
                await pilot.press("tab")
                self.assertEqual(path_input.value, "child")

                path_input.value = "child"
                await pilot.press("home")
                self.assertEqual(path_input.cursor_position, 0)
                await pilot.press("end")
                self.assertEqual(path_input.cursor_position, len("child"))
                path_input.value = ""
                await pilot.press("c", "h", "i", "l", "d")
                self.assertEqual(path_input.value, "child")
                self.assertTrue(app.cache.enabled)
                await pilot.press("escape")
                self.assertEqual(app.model.current_path, root)
                self.assertNotIsInstance(app.screen, GoToPathScreen)

    async def test_go_to_path_arrows_select_matches_after_typing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "bar").mkdir()
            (root / "baz").mkdir()
            (root / "other").mkdir()
            app = CompsizerApp(root, runner=FakeRunner())

            async with app.run_test(size=(100, 25)) as pilot:
                await pilot.press("g")
                self.assertIsInstance(app.screen, GoToPathScreen)
                path_input = app.screen.query_one("#goto-path-input", Input)
                path_input.value = ""
                await pilot.press("b", "a")

                suggestions = app.screen.query_one("#path-suggestions", ListView)
                for _ in range(100):
                    if len(suggestions.children) == 2:
                        break
                    await pilot.pause(0.01)

                self.assertEqual(
                    [item.entry.name for item in suggestions.children],
                    ["bar", "baz"],
                )
                self.assertEqual(suggestions.index, 0)
                self.assertIs(app.focused, path_input)

                await pilot.press("down")
                self.assertEqual(suggestions.index, 1)
                self.assertEqual(
                    suggestions.highlighted_child.entry.name,
                    "baz",
                )
                await pilot.press("up")
                self.assertEqual(suggestions.index, 0)
                self.assertEqual(
                    suggestions.highlighted_child.entry.name,
                    "bar",
                )

                await pilot.press("down", "tab")
                self.assertEqual(path_input.value, "baz")

    async def test_go_to_path_limits_rendered_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            source = root / "source"
            source.mkdir()
            entries = tuple(
                DirectoryEntry(source / f"child-{index:03}", f"child-{index:03}")
                for index in range(101)
            )
            app = CompsizerApp(root, runner=FakeRunner())
            original_enumerator = enumerate_directories

            def enumerate_with_large_parent(path: Path) -> DirectoryListing:
                if path == source:
                    return DirectoryListing(source, entries)
                return original_enumerator(path)

            with patch(
                "compsizer.screens.enumerate_directories",
                side_effect=enumerate_with_large_parent,
            ):
                async with app.run_test(size=(110, 30)) as pilot:
                    await pilot.press("g")
                    path_input = app.screen.query_one("#goto-path-input", Input)
                    path_input.value = f"{source}{os.sep}"
                    list_view = app.screen.query_one("#path-suggestions", ListView)
                    status_label = app.screen.query_one(
                        "#path-suggestion-status", Static
                    )
                    for _ in range(100):
                        status_text = str(status_label.render())
                        if (
                            len(list_view.children) == 100
                            and "Showing first 100 of 101" in status_text
                        ):
                            break
                        await pilot.pause(0.01)

                    self.assertEqual(len(list_view.children), 100)
                    status_text = status_label.render()
                    self.assertIn("Showing first 100 of 101", str(status_text))

    async def test_go_to_path_cancel_during_validation_stays_responsive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            app = CompsizerApp(root, runner=FakeRunner())
            validation_started = threading.Event()
            release_validation = threading.Event()

            def blocked_is_directory(_path: str) -> bool:
                validation_started.set()
                release_validation.wait()
                return True

            async with app.run_test(size=(100, 25)) as pilot:
                await pilot.press("g")
                path_input = app.screen.query_one("#goto-path-input", Input)
                path_input.value = str(child)

                with patch(
                    "compsizer.screens.os.path.isdir",
                    side_effect=blocked_is_directory,
                ):
                    try:
                        await pilot.press("enter")
                        for _ in range(100):
                            if validation_started.is_set():
                                break
                            await pilot.pause(0.01)
                        self.assertTrue(validation_started.is_set())

                        await pilot.press("escape")
                        self.assertNotIsInstance(app.screen, GoToPathScreen)
                        self.assertEqual(app.model.current_path, root)
                    finally:
                        release_validation.set()

    async def test_error_rows_wait_for_refresh_before_retrying(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            runner = ErrorRunner()
            app = CompsizerApp(root, runner=runner)

            async with app.run_test(size=(100, 30)) as pilot:
                for _ in range(100):
                    records = tuple(app.model.records.values())
                    if records and records[0].result.state is ScanState.ERROR:
                        break
                    await pilot.pause(0.01)
                self.assertEqual(runner.calls, [child])

                await pilot.pause(0.1)
                self.assertEqual(runner.calls, [child])

                await pilot.press("r")
                for _ in range(100):
                    records = tuple(app.model.records.values())
                    if (
                        len(runner.calls) == 2
                        and records
                        and records[0].result.state is ScanState.ERROR
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertEqual(runner.calls, [child, child])
                await pilot.pause(0.1)
                self.assertEqual(runner.calls, [child, child])

    async def test_i_opens_selected_scan_details_with_full_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            app = CompsizerApp(root, runner=ErrorRunner())

            async with app.run_test(size=(100, 30)) as pilot:
                for _ in range(100):
                    records = tuple(app.model.records.values())
                    if records and records[0].result.state is ScanState.ERROR:
                        break
                    await pilot.pause(0.01)

                await pilot.press("home")
                await pilot.press("i")
                await pilot.pause()

                self.assertIsInstance(app.screen, ScanDetailsScreen)
                details_screen = app.screen
                details_text = details_screen.query_one(
                    "#scan-details-text", Static
                ).render()
                self.assertIn("test scan failure", str(details_text))

                await pilot.press("escape")
                self.assertNotIsInstance(app.screen, ScanDetailsScreen)

    async def _wait_until(
        self, condition: Callable[[], bool], timeout: float = 15.0
    ) -> None:
        """Fail if an application condition does not become true in time."""

        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("The application did not reach the expected state.")
            await asyncio.sleep(0.01)

    @unittest.skipUnless(os.name == "posix", "Btrfs scans require POSIX")
    async def test_btrfs_files_are_scanned_when_sorting_changes_the_page(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "folder").mkdir()
            for index in range(2 * DIRECTORY_PAGE_SIZE + 30):
                (root / f"file-{index:03}").write_bytes(b"x")
            runner = FakeCompsizeRunner()
            app = CompsizerApp(root, runner=runner)

            def page_records() -> list[DirectoryRecord]:
                start = app._page_index * DIRECTORY_PAGE_SIZE
                return app.model.sorted_records()[start : start + DIRECTORY_PAGE_SIZE]

            with patch.object(app, "_filesystem_type_for_path", return_value="btrfs"):
                async with app.run_test(size=(120, 40)) as pilot:
                    await self._wait_until(
                        lambda: (
                            len(app.model.records) == 2 * DIRECTORY_PAGE_SIZE + 31
                            and app._current_filesystem_type == "btrfs"
                            and len(app._row_items) == DIRECTORY_PAGE_SIZE
                            and not app._row_render_lock.locked()
                        )
                    )
                    await pilot.pause()
                    app.model.sort_mode = SortMode.RATIO
                    app.action_next_page()
                    app.action_next_page()
                    await self._wait_until(
                        lambda: (
                            len(app._row_items) == 31
                            and not app._row_render_lock.locked()
                        )
                    )
                    await pilot.pause()
                    self.assertEqual(app._page_index, 2)
                    self.assertEqual(runner.file_calls, [])

                    runner.release_directories.set()
                    await self._wait_until(
                        lambda: (
                            app._page_index == 0
                            and all(
                                record.result.state is ScanState.COMPLETE
                                for record in page_records()
                            )
                        )
                    )

                    self.assertLessEqual(
                        runner.maximum_active_files, DEFAULT_CONCURRENCY
                    )
                    self.assertEqual(
                        len(runner.file_calls), len(set(runner.file_calls))
                    )

    @unittest.skipUnless(os.name == "posix", "Btrfs scans require POSIX")
    async def test_btrfs_file_change_during_scan_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            payload = root / "payload.bin"
            payload.write_bytes(b"before")

            class ChangingRunner(FakeCompsizeRunner):
                """Modify the file while its measurement is active."""

                async def scan(self, path: Path) -> ScanResult:
                    """Change the file before returning its measurement."""

                    os.utime(path, ns=(1, 1))
                    return await super().scan(path)

            app = CompsizerApp(root, runner=ChangingRunner())
            with patch.object(app, "_filesystem_type_for_path", return_value="btrfs"):
                async with app.run_test(size=(120, 40)):
                    await self._wait_until(
                        lambda: any(
                            record.result.state is ScanState.ERROR
                            for record in app.model.records.values()
                        )
                    )
                    (record,) = app.model.records.values()
                    self.assertIn(
                        "File changed during measurement", record.result.error or ""
                    )

    async def test_ntfs_file_rows_show_per_file_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            payload = root / "payload.bin"
            payload.write_bytes(b"fixture")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    payload.name: WindowsFileMetadata(
                        file_identity=(1, b"payload-id"),
                        logical_size=4096,
                        allocated_size=2048,
                        is_directory=False,
                        is_reparse_point=False,
                        is_compressed=True,
                        is_sparse=True,
                    )
                },
            )
            app = CompsizerApp(root, runner=WindowsScanRunner(api))

            async with app.run_test(size=(110, 30)) as pilot:
                file_row = None
                for _ in range(100):
                    file_row = next(
                        (
                            row
                            for row in app._row_widgets.values()
                            if row.record.entry.name == payload.name
                        ),
                        None,
                    )
                    if (
                        file_row is not None
                        and file_row.record.result.state is ScanState.COMPLETE
                        and file_row.size.width > 0
                    ):
                        break
                    await pilot.pause(0.01)

                self.assertIsNotNone(file_row)
                assert file_row is not None
                result = file_row.record.result
                self.assertIs(result.scan_method, ScanMethod.NTFS_METADATA)
                row_text = file_row.render().plain
                self.assertIn("50.0%", row_text)
                self.assertIn("▓", row_text)
                self.assertEqual(
                    row_text[-FLAGS_COLUMN_WIDTH:].strip(),
                    "CS",
                )

                await pilot.press("home")
                await pilot.press("i")
                details_text = app.screen.query_one(
                    "#scan-details-text", Static
                ).render()
                self.assertIn("Allocated size: 2.0 KiB (2048 bytes)", str(details_text))
                self.assertIn("Logical size: 4.0 KiB (4096 bytes)", str(details_text))
                self.assertIn(
                    "NTFS-compressed files: 1; sparse files: 1.",
                    str(details_text),
                )

    async def test_details_show_filesystem_and_scan_method(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            (child / "payload.bin").write_bytes(b"payload")
            api = FakeWindowsFileApi(
                "NTFS",
                {
                    "payload.bin": WindowsFileMetadata(
                        file_identity=(1, b"payload-id"),
                        logical_size=4096,
                        allocated_size=2048,
                        is_directory=False,
                        is_reparse_point=False,
                        is_compressed=False,
                        is_sparse=False,
                    )
                },
            )
            app = CompsizerApp(root, runner=WindowsScanRunner(api))

            async with app.run_test(size=(100, 30)) as pilot:
                for _ in range(100):
                    rows = tuple(app._row_widgets.values())
                    if (
                        rows
                        and rows[0].record.result.state is ScanState.COMPLETE
                        and rows[0].record.result.filesystem_type == "NTFS"
                    ):
                        break
                    await pilot.pause(0.01)

                await pilot.press("home")
                await pilot.press("i")
                await pilot.pause()

                details_text = app.screen.query_one(
                    "#scan-details-text", Static
                ).render()
                self.assertIn("Filesystem: NTFS", str(details_text))
                self.assertIn("Scan method: NTFS metadata", str(details_text))
                self.assertIn("Compression: not found", str(details_text))
                self.assertIn("Unique files measured: 1", str(details_text))
                self.assertIn("Allocated size: 2.0 KiB (2048 bytes)", str(details_text))
                self.assertIn("Logical size: 4.0 KiB (4096 bytes)", str(details_text))

    async def test_details_show_btrfs_type_sizes_and_file_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "child").mkdir()

            class BtrfsDetailsRunner:
                """Return one report with per-type size and file data."""

                async def scan(self, path: Path) -> ScanResult:
                    return ScanResult(
                        path=path,
                        state=ScanState.COMPLETE,
                        disk_usage_bytes=400,
                        uncompressed_bytes=1000,
                        referenced_bytes=1200,
                        filesystem_type="btrfs",
                        scan_method=ScanMethod.COMPSIZE,
                        compression_status=CompressionStatus.PRESENT,
                        compression_type_stats=(
                            CompressionTypeStats("none", 100, 100),
                            CompressionTypeStats("zstd", 300, 900),
                        ),
                        files_scanned=3,
                    )

                async def close(self) -> None:
                    return None

            app = CompsizerApp(root, runner=BtrfsDetailsRunner())

            async with app.run_test(size=(110, 30)) as pilot:
                for _ in range(100):
                    rows = tuple(app._row_widgets.values())
                    if rows and rows[0].record.result.state is ScanState.COMPLETE:
                        break
                    await pilot.pause(0.01)

                await pilot.press("home")
                await pilot.press("i")
                await pilot.pause()

                details_text = app.screen.query_one(
                    "#scan-details-text", Static
                ).render()
                self.assertIn("Files processed: 3", str(details_text))
                self.assertIn("Btrfs size by compression type:", str(details_text))
                self.assertIn(
                    "none: Disk usage 100 B (100 bytes); uncompressed "
                    "100 B (100 bytes)",
                    str(details_text),
                )
                self.assertIn(
                    "zstd: Disk usage 300 B (300 bytes); uncompressed "
                    "900 B (900 bytes)",
                    str(details_text),
                )

    async def test_filesystem_badges_mark_different_and_unsupported_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "ntfs-volume").mkdir()
            (root / "exfat-volume").mkdir()
            (root / "link-volume").mkdir()

            class MixedFilesystemApi(FakeWindowsFileApi):
                def filesystem_type(self, path: Path) -> str:
                    self.filesystem_paths.append(path)
                    return "NTFS" if path.name == "ntfs-volume" else "exFAT"

            api = MixedFilesystemApi(
                "exFAT",
                {
                    "link-volume": WindowsFileMetadata(
                        file_identity=None,
                        logical_size=0,
                        allocated_size=0,
                        is_directory=True,
                        is_reparse_point=True,
                        is_compressed=False,
                        is_sparse=False,
                    )
                },
            )
            runner = WindowsScanRunner(api)
            app = CompsizerApp(root, runner=runner)

            async with app.run_test(size=(120, 30)) as pilot:
                expected_badges = {
                    "ntfs-volume": "[NTFS]",
                    "exfat-volume": "[exFAT]",
                    "link-volume": "[link]",
                }
                for _ in range(100):
                    rows = tuple(app._row_widgets.values())
                    if (
                        len(rows) == 3
                        and all(
                            row.record.result.state
                            in {ScanState.COMPLETE, ScanState.UNAVAILABLE}
                            for row in rows
                        )
                        and app._current_filesystem_type == "exFAT"
                        and all(
                            expected_badges[row.record.entry.name] in row.render().plain
                            for row in rows
                        )
                    ):
                        break
                    await pilot.pause(0.01)

                row_text = {row.record.entry.name: row.render().plain for row in rows}
                self.assertEqual(
                    set(row_text), {"ntfs-volume", "exfat-volume", "link-volume"}
                )
                self.assertIn("[NTFS]", row_text["ntfs-volume"])
                self.assertIn("[exFAT]", row_text["exfat-volume"])
                self.assertIn("[link]", row_text["link-volume"])
                link_record = next(
                    row.record for row in rows if row.record.entry.name == "link-volume"
                )
                self.assertTrue(link_record.result.is_reparse_point)
                await pilot.press("end")
                await pilot.press("i")
                await pilot.pause()
                details_text = app.screen.query_one(
                    "#scan-details-text", Static
                ).render()
                self.assertIn("Scan details: link-volume", str(details_text))
                self.assertIn("Filesystem: not resolved", str(details_text))

    async def test_column_header_fields_align_with_visible_row(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "child").mkdir()
            app = CompsizerApp(root, runner=FakeRunner())

            async with app.run_test(size=(120, 30)) as pilot:
                header = app.query_one("#column-label", DirectoryColumnHeader)
                for _ in range(100):
                    rows = tuple(app._row_widgets.values())
                    if (
                        rows
                        and rows[0].record.result.state is ScanState.COMPLETE
                        and header.size.width > 0
                        and header.size.width == rows[0].size.width
                    ):
                        break
                    await pilot.pause(0.01)

                row = next(iter(app._row_widgets.values()))
                header_text = header.render().plain
                row_text = row.render().plain

                self.assertEqual(header.size.width, row.size.width)
                self.assertEqual(header_text.index("T"), row_text.index("D"))
                self.assertEqual(header_text.index("Bar"), row_text.index("▓"))
                self.assertEqual(
                    header_text.rindex("Used/Ratio") + len("Used/Ratio"),
                    row_text.rindex("10.0%") + len("10.0%"),
                )
                self.assertEqual(
                    header_text.rindex("Size") + len("Size"),
                    row_text.rindex("100 B") + len("100 B"),
                )
                self.assertEqual(
                    header_text.index("Flags"), len(row_text) - FLAGS_COLUMN_WIDTH
                )
                self.assertEqual(row_text[-FLAGS_COLUMN_WIDTH:].strip(), "?")

    async def test_help_paragraphs_do_not_contain_forced_line_breaks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            app = CompsizerApp(Path(temporary_directory), runner=FakeRunner())

            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("?")
                await pilot.pause()

                help_text = app.screen.query_one("#help-text", Static).render().plain
                self.assertIn(
                    "disk usage (▓) in the text color and savings (▒) "
                    "in the theme's success color",
                    help_text,
                )
                self.assertIn(
                    "directory rows show uncompressed extent bytes and file rows "
                    "show logical size",
                    help_text,
                )
                self.assertIn("Size sorting keeps directories first", help_text)
                self.assertIn(
                    "Bar lengths can change as larger file results arrive", help_text
                )
                self.assertIn("allocated bytes with logical bytes", help_text)
                self.assertIn("a               Show About and license", help_text)

    async def test_about_shows_copyright_and_license(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            app = CompsizerApp(Path(temporary_directory), runner=FakeRunner())

            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("a")
                await pilot.pause()

                about_text = app.screen.query_one("#about-text", Static).render().plain
                self.assertIn("Copyright (C) 2026 Christoph Haunschmidt", about_text)
                self.assertIn("GNU General Public License v3.0 or later", about_text)
                self.assertIn("GPL-3.0-or-later", about_text)
                self.assertIn("full license text is in LICENSE", about_text)

                await pilot.press("escape")
                await pilot.pause()
                app.screen.query_one("#directory-list", ListView)

    async def test_status_diagnostics_fit_within_two_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            app = CompsizerApp(Path(temporary_directory), runner=FakeRunner())

            async with app.run_test(size=(80, 20)) as pilot:
                await pilot.pause(0.05)
                app.model.listing_warning = "Long diagnostic. " * 200
                app._update_status()

                status = app.query_one("#status")
                rendered = status.render().plain
                maximum_cells = max(1, status.size.width - 2) * 2
                self.assertLessEqual(len(rendered), maximum_cells)
                self.assertTrue(rendered.endswith("…"))

    async def test_refresh_reloads_tree_and_invalidates_current_path_cache(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            old_child = child / "old"
            old_child.mkdir()
            app = CompsizerApp(root, runner=FakeRunner())

            async with app.run_test(size=(100, 30)) as pilot:
                tree = app.query_one("#directory-tree", Tree)
                for _ in range(100):
                    tree_child = next(
                        (node for node in tree.root.children if node.data == child),
                        None,
                    )
                    if app.cache.get(child) is not None and tree_child is not None:
                        break
                    await pilot.pause(0.01)
                self.assertIsNotNone(app.cache.get(child))
                self.assertIsNotNone(tree_child)
                if tree_child is None:
                    self.fail("The directory tree did not load the child path.")

                tree_child.expand()
                for _ in range(100):
                    if any(node.data == old_child for node in tree_child.children):
                        break
                    await pilot.pause(0.01)
                self.assertIn(old_child, [node.data for node in tree_child.children])

                await pilot.press("enter")
                for _ in range(100):
                    if app.model.current_path == child:
                        break
                    await pilot.pause(0.01)
                self.assertEqual(app.model.current_path, child)

                new_child = child / "new"
                new_child.mkdir()
                await pilot.press("r")
                self.assertIsNone(app.cache.get(child))
                for _ in range(100):
                    names = {record.entry.name for record in app.model.records.values()}
                    tree_names = {node.data for node in tree_child.children}
                    if "new" in names and new_child in tree_names:
                        break
                    await pilot.pause(0.01)

                self.assertEqual(
                    {record.entry.name for record in app.model.records.values()},
                    {"new", "old"},
                )
                self.assertIn(new_child, [node.data for node in tree_child.children])

                app._invalidate_tree_subtree(child)
                with (
                    patch(
                        "compsizer.app.enumerate_directories",
                        return_value=DirectoryListing(child, error="temporary failure"),
                    ),
                    self.assertLogs("compsizer", level="WARNING"),
                ):
                    await app._load_tree_children(tree_child)
                self.assertEqual(
                    {node.data for node in tree_child.children},
                    {old_child, new_child},
                )

    async def test_large_directory_rows_are_paginated_and_browsable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for index in range(205):
                (root / f"child-{index:03d}").mkdir()
            app = CompsizerApp(root, runner=FakeRunner(delay=30.0))

            async with app.run_test(size=(120, 30)) as pilot:
                directory_list = app.query_one("#directory-list", ListView)
                tree = app.query_one("#directory-tree", Tree)

                async def wait_for_page(
                    page_index: int,
                    selected_path: Path,
                    row_count: int,
                ) -> None:
                    for _ in range(200):
                        visible_names = [
                            row.record.entry.name for row in app._row_widgets.values()
                        ]
                        if (
                            app._page_index == page_index
                            and app.model.selected_path == selected_path
                            and len(directory_list.children) == row_count
                            and visible_names
                            and visible_names[0] == selected_path.name
                        ):
                            return
                        await pilot.pause(0.01)
                    self.fail(
                        f"Directory page {page_index + 1} did not finish loading."
                    )

                for _ in range(100):
                    if (
                        len(app.model.records) == 205
                        and len(directory_list.children) == DIRECTORY_PAGE_SIZE
                        and len(tree.root.children) == TREE_CHILD_LIMIT + 1
                        and "page 1/3" in app.query_one("#status").render().plain
                        and "205 entries" in app.query_one("#status").render().plain
                    ):
                        break
                    await pilot.pause(0.01)

                self.assertEqual(len(app.model.records), 205)
                self.assertEqual(len(directory_list.children), DIRECTORY_PAGE_SIZE)
                self.assertEqual(len(tree.root.children), TREE_CHILD_LIMIT + 1)
                status_text = app.query_one("#status").render().plain
                self.assertIn("page 1/3", status_text)
                self.assertIn("205 entries", status_text)

                await pilot.press("pagedown")
                await wait_for_page(1, root / "child-100", DIRECTORY_PAGE_SIZE)
                self.assertEqual(app._page_index, 1)
                self.assertEqual(app.model.selected_path, root / "child-100")

                await pilot.press("pagedown")
                await wait_for_page(2, root / "child-200", 5)
                self.assertEqual(app._page_index, 2)
                self.assertEqual(app.model.selected_path, root / "child-200")

                await pilot.press("pageup")
                await wait_for_page(1, root / "child-100", DIRECTORY_PAGE_SIZE)
                self.assertEqual(app._page_index, 1)
                self.assertEqual(app.model.selected_path, root / "child-100")

                await pilot.press("pagedown")
                await wait_for_page(2, root / "child-200", 5)
                self.assertEqual(app._page_index, 2)
                self.assertEqual(app.model.selected_path, root / "child-200")

                await pilot.press("enter")
                for _ in range(200):
                    if (
                        app.model.current_path == root / "child-200"
                        and not app.model.records
                        and "page 1/1" in app.query_one("#status").render().plain
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertEqual(app.model.current_path, root / "child-200")

    async def test_home_and_end_keep_cursor_and_scroll_in_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            for index in range(40):
                (root / f"directory-{index:02d}").mkdir()
            app = CompsizerApp(root, runner=FakeRunner(delay=10.0))

            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause(0.1)
                directory_list = app.query_one("#directory-list", ListView)
                for _ in range(100):
                    if len(directory_list.children) == 40:
                        break
                    await pilot.pause(0.01)
                self.assertEqual(len(directory_list.children), 40)
                for _ in range(100):
                    row_render_task = app._row_refresh_task
                    if directory_list.max_scroll_y > 0 and (
                        row_render_task is None or row_render_task.done()
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertGreater(directory_list.max_scroll_y, 0)
                await pilot.pause(0.05)
                app.set_focus(directory_list)
                await pilot.press("end")
                for _ in range(100):
                    if directory_list.index == 39 and directory_list.scroll_y > 0:
                        break
                    await pilot.pause(0.01)
                self.assertEqual(directory_list.index, 39)
                self.assertGreater(directory_list.scroll_y, 0)
                await pilot.press("home")
                for _ in range(100):
                    if directory_list.index == 0 and directory_list.scroll_y == 0:
                        break
                    await pilot.pause(0.01)
                self.assertEqual(directory_list.index, 0)
                self.assertEqual(directory_list.scroll_y, 0)

    async def test_keyboard_selection_survives_pending_row_reordering(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            values = {f"directory-{index:02d}": (index + 1) * 100 for index in range(8)}

            class GatedRunner(FakeRunner):
                """Hold scan results until the test confirms the first selection."""

                def __init__(self) -> None:
                    super().__init__(delay=0.15, uncompressed_by_name=values)
                    self.release_scans: asyncio.Event = asyncio.Event()

                async def scan(self, path: Path) -> ScanResult:
                    await self.release_scans.wait()
                    return await super().scan(path)

            runner = GatedRunner()
            app = CompsizerApp(root, runner=runner)
            for name in values:
                (root / name).mkdir()

            async with app.run_test(size=(120, 20)) as pilot:
                directory_list = app.query_one("#directory-list", ListView)
                for _ in range(100):
                    highlighted = directory_list.highlighted_child
                    highlighted_row = (
                        next(iter(highlighted.query(DirectoryRow)), None)
                        if highlighted is not None
                        else None
                    )
                    if (
                        len(directory_list.children) == len(values)
                        and app.model.selected_path == root / "directory-00"
                        and highlighted_row is not None
                        and highlighted_row.record.entry.path == root / "directory-00"
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertEqual(len(directory_list.children), len(values))
                self.assertEqual(app.model.selected_path, root / "directory-00")
                self.assertIsNotNone(highlighted_row)
                self.assertEqual(
                    highlighted_row.record.entry.path, root / "directory-00"
                )
                await pilot.press("down")
                selected_path = root / "directory-01"
                self.assertEqual(app.model.selected_path, selected_path)
                runner.release_scans.set()
                for _ in range(200):
                    highlighted = directory_list.highlighted_child
                    highlighted_row = (
                        next(iter(highlighted.query(DirectoryRow)), None)
                        if highlighted is not None
                        else None
                    )
                    if (
                        app.model.state_counts[ScanState.COMPLETE] == len(values)
                        and app.model.selected_path == selected_path
                        and highlighted_row is not None
                        and highlighted_row.record.entry.path == selected_path
                    ):
                        break
                    await pilot.pause(0.01)
                self.assertEqual(
                    app.model.state_counts[ScanState.COMPLETE], len(values)
                )
                self.assertEqual(app.model.selected_path, selected_path)
                self.assertIsNotNone(highlighted_row)
                self.assertEqual(highlighted_row.record.entry.path, selected_path)

    async def test_late_ui_work_is_ignored_after_unmount(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            (root / "child").mkdir()
            runner = FakeRunner()
            app = CompsizerApp(root, runner=runner)

            await app.on_unmount()
            await app._load_view(app.model.view_id, root)
            await app._on_scan_update(
                ScanJob(1, root / "child", app.model.view_id, 0),
                ScanResult(root / "child", ScanState.COMPLETE, 10, 20, 20),
            )

            self.assertTrue(runner.closed)

    async def test_elevated_scan_requires_consent_before_releasing_terminal(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            app = CompsizerApp(Path(temporary_directory), runner=FakeRunner())
            process = MagicMock(returncode=0)
            process.wait = AsyncMock()

            async with app.run_test(size=(100, 30)) as pilot:
                with (
                    patch.object(app, "suspend", return_value=nullcontext()) as suspend,
                    patch(
                        "compsizer.app.asyncio.create_subprocess_exec",
                        new_callable=AsyncMock,
                        return_value=process,
                    ) as create_subprocess,
                ):
                    authorization = asyncio.create_task(
                        app._authorize_elevated_scans(["test-command"])
                    )
                    await pilot.pause()
                    self.assertIsInstance(app.screen, ElevatedScanPrompt)
                    await pilot.press("n")
                    self.assertFalse(await authorization)
                    suspend.assert_not_called()

                    authorization = asyncio.create_task(
                        app._authorize_elevated_scans(["test-command"])
                    )
                    await pilot.pause()
                    await pilot.press("y")
                    self.assertTrue(await authorization)
                    suspend.assert_called_once()
                    create_subprocess.assert_awaited_once()
                    process.wait.assert_awaited_once()

                    authorization = asyncio.create_task(
                        app._authorize_elevated_scans(["test-command"])
                    )
                    await pilot.pause()
                    authorization.cancel()
                    await asyncio.gather(authorization, return_exceptions=True)
                    await pilot.pause()
                    self.assertNotIsInstance(app.screen, ElevatedScanPrompt)

    @unittest.skipUnless(os.name == "posix", "Uses POSIX shell test executables")
    async def test_declining_elevation_displays_du_size_estimates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            child = root / "child"
            child.mkdir()
            compsize = root / "compsize"
            sudo = root / "sudo"
            du = root / "du"
            self._write_executable(
                compsize,
                "printf '%s: Operation not permitted\\n' \"$4\" >&2\nexit 1\n",
            )
            self._write_executable(sudo, "exit 1\n")
            self._write_executable(
                du,
                'case " $* " in\n'
                '  *" --apparent-size "*) printf "1200\\tignored\\n" ;;\n'
                '  *) printf "700\\tignored\\n" ;;\n'
                "esac\n",
            )
            app = CompsizerApp(root)
            self.assertIsInstance(app.runner, CompsizeRunner)
            app.runner.executable = str(compsize)
            app.runner.sudo_executable = str(sudo)
            app.runner.fallback_runner = DuRunner(str(du))

            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)):
                async with app.run_test(size=(100, 30)) as pilot:
                    for _ in range(100):
                        if isinstance(app.screen, ElevatedScanPrompt):
                            break
                        await pilot.pause(0.01)
                    self.assertIsInstance(app.screen, ElevatedScanPrompt)
                    await pilot.press("n")

                    for _ in range(100):
                        result = next(iter(app.model.records.values())).result
                        if result.state is ScanState.COMPLETE and result.is_estimate:
                            break
                        await pilot.pause(0.01)

                    self.assertEqual(result.disk_usage_bytes, 700)
                    self.assertEqual(result.uncompressed_bytes, 1200)
                    self.assertIn("declined", result.warning or "")
                    row = next(iter(app._row_widgets.values()))
                    self.assertIn("~700 B", row.render().plain)
