import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import FakeRunner
from rich.color import ColorTriplet
from textual.theme import Theme

from compsizer.app import CompsizerApp
from compsizer.models import (
    CompressionStatus,
    DirectoryEntry,
    DirectoryRecord,
    EntryKind,
    ScanMethod,
    ScanResult,
    ScanState,
)
from compsizer.rendering import BarScales, ThemeStyles, render_bar
from compsizer.widgets import (
    FLAGS_COLUMN_WIDTH,
    NAME_COLUMN_WIDTH,
    RATIO_COLUMN_WIDTH,
    SIZE_COLUMN_WIDTH,
    TYPE_COLUMN_WIDTH,
    DirectoryColumnHeader,
    DirectoryRow,
)


class RenderingTests(unittest.TestCase):
    """Test visible graph behavior for complete size measurements."""

    def test_file_bar_uses_largest_current_directory_item(self) -> None:
        root = Path("/root")
        file_path = root / "file"
        file_entry = DirectoryEntry(file_path, "file", EntryKind.FILE, logical_size=100)
        file_result = ScanResult(
            file_path,
            ScanState.COMPLETE,
            disk_usage_bytes=25,
            uncompressed_bytes=100,
            referenced_bytes=100,
            scan_method=ScanMethod.COMPSIZE,
        )
        directory_path = root / "large-directory"
        directory_record = DirectoryRecord(
            DirectoryEntry(directory_path, "large-directory"),
            ScanResult(directory_path, ScanState.COMPLETE, 150, 200, 200),
            1,
        )
        scales = BarScales.from_records(
            [DirectoryRecord(file_entry, file_result, 0), directory_record]
        )
        row = DirectoryRow(
            DirectoryRecord(file_entry, file_result, 0),
            scales,
        )

        with patch("compsizer.widgets._directory_graph_width", return_value=8):
            rendered = row.render()

        self.assertIn("▓▒▒▒    ", rendered.plain)
        type_start = NAME_COLUMN_WIDTH + 1
        self.assertEqual(
            rendered.plain[type_start : type_start + TYPE_COLUMN_WIDTH], "F"
        )

    def test_shared_bar_scale_grows_when_a_larger_file_is_measured(self) -> None:
        root = Path("/root")
        directory_path = root / "directory"
        directory_result = ScanResult(directory_path, ScanState.COMPLETE, 75, 100, 100)
        directory_record = DirectoryRecord(
            DirectoryEntry(directory_path, "directory"), directory_result, 0
        )
        initial_scales = BarScales.from_records([directory_record])
        earlier_bar = render_bar(
            directory_result,
            initial_scales.maximum_for(directory_result),
            8,
        )

        file_path = root / "large-file"
        file_result = ScanResult(
            file_path,
            ScanState.COMPLETE,
            disk_usage_bytes=225,
            uncompressed_bytes=300,
            referenced_bytes=300,
            scan_method=ScanMethod.COMPSIZE,
        )
        updated_scales = initial_scales.include(file_result)
        updated_bar = render_bar(
            directory_result,
            updated_scales.maximum_for(directory_result),
            8,
        )

        self.assertEqual(initial_scales.maximum_for(directory_result), 100)
        self.assertEqual(updated_scales.maximum_for(directory_result), 300)
        self.assertNotEqual(earlier_bar.plain, updated_bar.plain)
        self.assertEqual(updated_bar.plain, "▓▓▒     ")

    def test_zero_size_complete_bar_is_blank(self) -> None:
        result = ScanResult(Path("/root/empty"), ScanState.COMPLETE, 0, 0, 0)

        bar = render_bar(result, maximum_size=0, width=8)

        self.assertEqual(bar.plain, " " * 8)

    def test_standalone_bar_uses_green_fallback_for_savings(self) -> None:
        result = ScanResult(Path("/root/tree"), ScanState.COMPLETE, 4, 8, 8)

        bar = render_bar(result, maximum_size=8, width=8)

        self.assertEqual(bar.plain, "▓" * 4 + "▒" * 4)
        self.assertEqual(
            [(span.start, span.end, span.style) for span in bar.spans],
            [(4, 8, "bright_green")],
        )

    def test_semantic_styles_use_theme_success_warning_and_error_colors(self) -> None:
        theme = Theme(
            name="custom-status-colors",
            primary="#123456",
            secondary="#654321",
            success="#12ab34",
            warning="#abcdef",
            error="#fedcba",
        )
        result = ScanResult(Path("/root/tree"), ScanState.COMPLETE, 4, 8, 8)
        error_result = ScanResult(Path("/root/error"), ScanState.ERROR)

        styles = ThemeStyles.from_theme(theme)
        bar = render_bar(result, maximum_size=8, width=8, theme_styles=styles)
        error_bar = render_bar(
            error_result, maximum_size=8, width=8, theme_styles=styles
        )

        self.assertEqual(bar.plain, "▓" * 4 + "▒" * 4)
        self.assertEqual(bar.spans[0].style.color.triplet, ColorTriplet(18, 171, 52))
        self.assertEqual(
            error_bar.spans[0].style.color.triplet, ColorTriplet(254, 220, 186)
        )
        self.assertEqual(styles.warning.color.triplet, ColorTriplet(171, 205, 239))

    def test_semantic_styles_use_theme_variable_overrides(self) -> None:
        theme = Theme(
            name="custom-status-overrides",
            primary="#123456",
            success="#12ab34",
            warning="#abcdef",
            error="#fedcba",
            variables={
                "success": "#ff00ff",
                "warning": "#00ffff",
                "error": "#ffff00",
            },
        )

        styles = ThemeStyles.from_theme(theme)

        self.assertEqual(styles.success.color.triplet, ColorTriplet(255, 0, 255))
        self.assertEqual(styles.warning.color.triplet, ColorTriplet(0, 255, 255))
        self.assertEqual(styles.error.color.triplet, ColorTriplet(255, 255, 0))

    def test_app_caches_row_styles_until_the_theme_changes(self) -> None:
        app = CompsizerApp(Path("/root"), runner=FakeRunner())
        default_styles = app.theme_styles_for_rows()

        self.assertIs(default_styles, app.theme_styles_for_rows())

        theme = Theme(
            name="cached-row-theme",
            primary="#123456",
            success="#ff00ff",
        )
        app.register_theme(theme)
        app.theme = theme.name
        updated_styles = app.theme_styles_for_rows()

        self.assertIsNot(default_styles, updated_styles)
        self.assertEqual(
            updated_styles.success.color.triplet, ColorTriplet(255, 0, 255)
        )
        self.assertIs(updated_styles, app.theme_styles_for_rows())

    def test_flags_distinguish_compressed_uncompressed_and_unknown(self) -> None:
        expected_flags = (
            (CompressionStatus.PRESENT, False, None, "C"),
            (CompressionStatus.ABSENT, False, None, ""),
            (CompressionStatus.UNKNOWN, False, None, "?"),
            (CompressionStatus.ABSENT, True, 1, "S"),
            (CompressionStatus.UNKNOWN, True, 1, "?S"),
        )

        for status, is_ntfs, sparse_files, expected in expected_flags:
            with self.subTest(status=status, is_ntfs=is_ntfs):
                result = ScanResult(
                    Path("/root/tree"),
                    ScanState.COMPLETE,
                    10,
                    20,
                    20,
                    is_ntfs=is_ntfs,
                    ntfs_sparse_files=sparse_files,
                    compression_status=status,
                )
                record = DirectoryRecord(DirectoryEntry(result.path, "tree"), result, 0)
                row = DirectoryRow(record, BarScales.from_records([record]))

                self.assertEqual(
                    row.render().plain[-FLAGS_COLUMN_WIDTH:].strip(), expected
                )

    def test_column_header_tracks_flexible_graph_width(self) -> None:
        header = DirectoryColumnHeader("Stored/Logical", "Logical Size")

        for width in (58, 60, 82, 120):
            with self.subTest(width=width):
                header_text = header.text_for_width(width).plain
                effective_width = max(
                    width,
                    NAME_COLUMN_WIDTH
                    + TYPE_COLUMN_WIDTH
                    + RATIO_COLUMN_WIDTH
                    + SIZE_COLUMN_WIDTH
                    + FLAGS_COLUMN_WIDTH
                    + 6,
                )
                graph_width = max(
                    1,
                    effective_width
                    - NAME_COLUMN_WIDTH
                    - TYPE_COLUMN_WIDTH
                    - RATIO_COLUMN_WIDTH
                    - SIZE_COLUMN_WIDTH
                    - FLAGS_COLUMN_WIDTH
                    - 5,
                )
                ratio_start = NAME_COLUMN_WIDTH + TYPE_COLUMN_WIDTH + graph_width + 3
                size_start = ratio_start + RATIO_COLUMN_WIDTH + 1
                flags_start = size_start + SIZE_COLUMN_WIDTH + 1

                self.assertEqual(header_text.index("Stored/Logical"), ratio_start)
                self.assertEqual(
                    header_text.index("Logical Size") + len("Logical Size"),
                    size_start + SIZE_COLUMN_WIDTH,
                )
                self.assertEqual(header_text.index("Flags"), flags_start)
