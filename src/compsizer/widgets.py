# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Entry rows, column header, and list view."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from rich.text import Text
from textual import events
from textual.message import Message
from textual.widgets import ListView, Static

from compsizer.models import (
    CompressionStatus,
    DirectoryEntry,
    DirectoryRecord,
    EntryKind,
    ScanMethod,
    ScanResult,
    ScanState,
)
from compsizer.rendering import (
    BarScales,
    ThemeStyles,
    _take_cells,
    format_bytes,
    format_ratio,
    pad_left,
    pad_right,
    render_bar,
    truncate_middle,
)

NAME_COLUMN_WIDTH = 26


TYPE_COLUMN_WIDTH = 1


RATIO_COLUMN_WIDTH = 14


SIZE_COLUMN_WIDTH = 13


FLAGS_COLUMN_WIDTH = 5


def _directory_graph_width(width: int) -> int:
    """Return the flexible graph width used by entry rows and headers."""

    column_widths = (
        NAME_COLUMN_WIDTH
        + TYPE_COLUMN_WIDTH
        + RATIO_COLUMN_WIDTH
        + SIZE_COLUMN_WIDTH
        + FLAGS_COLUMN_WIDTH
    )
    minimum_width = column_widths + 6
    fixed_width = column_widths + 5
    return max(1, max(width, minimum_width) - fixed_width)


class DirectoryColumnHeader(Static):
    """Render column labels using the same flexible width as entry rows."""

    def __init__(self, ratio_label: str, size_label: str) -> None:
        super().__init__(markup=False, id="column-label")
        self.ratio_label: str = ratio_label
        self.size_label: str = size_label

    def text_for_width(self, width: int) -> Text:
        """Build labels aligned to an entry row of the given width."""

        graph_width = _directory_graph_width(width)
        bar_label = _take_cells("Bar", graph_width)

        header = Text()
        header.append(pad_right("Entry", NAME_COLUMN_WIDTH))
        header.append(" ")
        header.append(pad_right("T", TYPE_COLUMN_WIDTH))
        header.append(" ")
        header.append(pad_right(bar_label, graph_width))
        header.append(" ")
        header.append(pad_left(self.ratio_label, RATIO_COLUMN_WIDTH))
        header.append(" ")
        header.append(pad_left(self.size_label, SIZE_COLUMN_WIDTH))
        header.append(" ")
        header.append(pad_right("Flags", FLAGS_COLUMN_WIDTH))
        return header

    def render(self) -> Text:
        """Render labels using the header's current allocated width."""

        return self.text_for_width(self.size.width)

    def on_resize(self, _event: events.Resize) -> None:
        """Refresh labels when the content pane changes width."""

        self.refresh()


@runtime_checkable
class ThemeStylesProvider(Protocol):
    """Protocol for applications that resolve theme styles for rows."""

    def theme_styles_for_rows(self) -> ThemeStyles:
        """Return the row styles of the active theme."""


class DirectoryRow(Static):
    """Render one filesystem entry with responsive columns."""

    def __init__(
        self,
        record: DirectoryRecord,
        bar_scales: BarScales,
        filesystem_badge: str | None = None,
    ) -> None:
        super().__init__(markup=False, classes="directory-row")
        self.record: DirectoryRecord = record
        self.bar_scales: BarScales = bar_scales
        self.filesystem_badge: str | None = filesystem_badge
        self.tooltip = self._tooltip_text(record.result, record.entry)

    @staticmethod
    def _tooltip_text(
        result: ScanResult,
        entry: DirectoryEntry | None = None,
    ) -> str | None:
        """Combine file sizes, errors, warnings, and filesystem details."""

        details = [result.error] if result.error else []
        if entry is not None and entry.kind is EntryKind.FILE:
            logical_size = (
                result.uncompressed_bytes
                if result.is_ntfs and result.state is ScanState.COMPLETE
                else entry.logical_size
            )
            details.append(f"Logical size: {format_bytes(logical_size)}")
            if result.scan_method is ScanMethod.COMPSIZE:
                details.extend(
                    (
                        f"Disk Usage: {format_bytes(result.disk_usage_bytes)}",
                        f"Uncompressed: {format_bytes(result.uncompressed_bytes)}",
                        f"Referenced: {format_bytes(result.referenced_bytes)}",
                    )
                )
            elif result.is_ntfs:
                details.append(
                    f"Allocated size: {format_bytes(result.disk_usage_bytes)}"
                )
                details.append(f"Stored/logical ratio: {format_ratio(result.ratio)}")
                if result.compression_status is CompressionStatus.PRESENT:
                    details.append("NTFS compression: found")
                elif result.compression_status is CompressionStatus.ABSENT:
                    details.append("NTFS compression: not found")
                if result.ntfs_sparse_files:
                    details.append("NTFS sparse file")
        if result.warning and (result.is_ntfs or not result.error):
            details.append(result.warning)
        if result.ntfs_summary and (entry is None or entry.kind is not EntryKind.FILE):
            details.append(result.ntfs_summary)
        return " ".join(item for item in details if item) or None

    def update_record(
        self,
        record: DirectoryRecord,
        bar_scales: BarScales,
        filesystem_badge: str | None = None,
    ) -> None:
        """Replace row data and refresh its display."""

        self.record = record
        self.bar_scales = bar_scales
        self.filesystem_badge = filesystem_badge
        self.tooltip = self._tooltip_text(record.result, record.entry)
        self.refresh()

    def on_resize(self, _event: events.Resize) -> None:
        """Refresh the bar when the terminal width changes."""

        self.refresh()

    def render(self) -> Text:
        """Build a row using fixed data columns and a flexible graph."""

        result = self.record.result
        if self.record.entry.kind is EntryKind.FILE:
            return self._render_file_row(result)
        graph_width = _directory_graph_width(self.size.width)
        name = self.record.entry.name
        if self.filesystem_badge:
            name = f"{name} [{self.filesystem_badge}]"
        name = truncate_middle(name, NAME_COLUMN_WIDTH)
        ratio_or_used = (
            format_bytes(result.disk_usage_bytes)
            if result.is_estimate
            else format_ratio(result.ratio)
        )
        if result.is_estimate and result.disk_usage_bytes is not None:
            ratio_or_used = f"~{ratio_or_used}"
        size = format_bytes(result.uncompressed_bytes)
        if result.is_estimate and result.uncompressed_bytes is not None:
            size = f"~{size}"
        flags = self._flags_text(result)
        if result.state is ScanState.ERROR and not result.has_statistics:
            ratio_or_used = "error"
            size = "error"
        elif result.state is ScanState.UNAVAILABLE:
            ratio_or_used = "—"
            size = "—"

        theme_styles: ThemeStyles | None = None
        if self.is_attached and isinstance(self.app, ThemeStylesProvider):
            theme_styles = self.app.theme_styles_for_rows()

        line = Text()
        line.append(pad_right(name, NAME_COLUMN_WIDTH))
        line.append(" ")
        line.append(pad_right("D", TYPE_COLUMN_WIDTH))
        line.append(" ")
        line.append(
            render_bar(
                result,
                self.bar_scales.maximum_for(result),
                graph_width,
                theme_styles=theme_styles,
            )
        )
        line.append(" ")
        ratio_start = len(line.plain)
        line.append(pad_left(ratio_or_used, RATIO_COLUMN_WIDTH))
        line.append(" ")
        size_start = len(line.plain)
        line.append(pad_left(size, SIZE_COLUMN_WIDTH))
        line.append(" ")
        line.append(pad_right(flags, FLAGS_COLUMN_WIDTH))
        if result.state is ScanState.ERROR:
            line.stylize(
                theme_styles.error if theme_styles is not None else "red",
                ratio_start,
                len(line.plain),
            )
        elif result.state in {ScanState.RUNNING, ScanState.UNAVAILABLE}:
            line.stylize("dim", ratio_start, len(line.plain))
        elif result.warning:
            line.stylize(
                theme_styles.warning if theme_styles is not None else "yellow",
                ratio_start,
                size_start,
            )
        return line

    def _render_file_row(self, result: ScanResult) -> Text:
        """Render a file's logical size and filesystem-specific measurements."""

        entry = self.record.entry
        graph_width = _directory_graph_width(self.size.width)
        name = truncate_middle(entry.name, NAME_COLUMN_WIDTH)
        disk_size = (
            format_ratio(result.ratio)
            if result.is_ntfs
            else format_bytes(result.disk_usage_bytes)
        )
        logical_size = format_bytes(
            result.uncompressed_bytes
            if result.is_ntfs and result.state is ScanState.COMPLETE
            else entry.logical_size
        )
        if result.state is ScanState.PENDING:
            disk_size = "pending"
        elif result.state is ScanState.RUNNING:
            disk_size = "scanning"
        elif result.state is ScanState.ERROR:
            disk_size = "error"
        elif result.state is ScanState.UNAVAILABLE:
            disk_size = "—"
        if result.is_estimate and result.disk_usage_bytes is not None:
            disk_size = f"~{disk_size}"
        line = Text()
        line.append(pad_right(name, NAME_COLUMN_WIDTH))
        line.append(" ")
        line.append(pad_right("F", TYPE_COLUMN_WIDTH))
        line.append(" ")
        theme_styles: ThemeStyles | None = None
        if self.is_attached and isinstance(self.app, ThemeStylesProvider):
            theme_styles = self.app.theme_styles_for_rows()
        bar = (
            render_bar(
                result,
                self.bar_scales.maximum_for(result),
                graph_width,
                theme_styles=theme_styles,
            )
            if result.state is ScanState.COMPLETE
            and (
                result.scan_method is ScanMethod.COMPSIZE
                or result.is_ntfs
                and result.scan_method is ScanMethod.NTFS_METADATA
            )
            else Text("·" * graph_width, style="dim")
        )
        line.append(bar)
        line.append(" ")
        line.append(pad_left(disk_size, RATIO_COLUMN_WIDTH))
        line.append(" ")
        line.append(pad_left(logical_size, SIZE_COLUMN_WIDTH))
        line.append(" ")
        line.append(pad_right(self._flags_text(result), FLAGS_COLUMN_WIDTH))
        return line

    @staticmethod
    def _flags_text(result: ScanResult) -> str:
        """Show observed compression and sparse data, or unknown compression."""

        flags: list[str] = []
        if result.compression_status is CompressionStatus.PRESENT:
            flags.append("C")
        elif result.compression_status is CompressionStatus.UNKNOWN:
            flags.append("?")
        if result.is_ntfs and (result.ntfs_sparse_files or 0) > 0:
            flags.append("S")
        return "".join(flags)


class DirectoryListView(ListView):
    """List view that reports viewport changes to the scan scheduler."""

    class VisibilityChanged(Message):
        """Indicate that a different set of rows is visible."""

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        """Keep the base scroll behavior and notify the application."""

        super().watch_scroll_y(old_value, new_value)
        if round(old_value) != round(new_value):
            self.post_message(self.VisibilityChanged())

    def on_resize(self, _event: events.Resize) -> None:
        """Notify the scheduler when resizing changes the visible rows."""

        self.post_message(self.VisibilityChanged())
