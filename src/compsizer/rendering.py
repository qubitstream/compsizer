# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Text formatting, size bars, and theme styles."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual.color import Color, ColorParseError
from textual.theme import Theme

from compsizer.models import DirectoryRecord, ScanResult, ScanState

DEFAULT_BAR_SAVINGS_STYLE = "bright_green"


def _take_cells(value: str, width: int, *, from_end: bool = False) -> str:
    """Take a string prefix or suffix that fits a terminal cell width."""

    if width <= 0:
        return ""
    if not from_end:
        result = ""
        for character in value:
            candidate = result + character
            if cell_len(candidate) > width:
                break
            result = candidate
        return result
    result = ""
    for character in reversed(value):
        candidate = character + result
        if cell_len(candidate) > width:
            break
        result = candidate
    return result


def truncate_middle(value: str, width: int) -> str:
    """Truncate a display name while retaining its beginning and end."""

    if width <= 0:
        return ""
    if cell_len(value) <= width:
        return value
    if width == 1:
        return "…"
    content_width = width - 1
    left_width = (content_width + 1) // 2
    right_width = content_width // 2
    return f"{_take_cells(value, left_width)}…{_take_cells(value, right_width, from_end=True)}"


def pad_right(value: str, width: int) -> str:
    """Pad a terminal string on the right to a cell width."""

    return f"{value}{' ' * max(0, width - cell_len(value))}"


def pad_left(value: str, width: int) -> str:
    """Pad a terminal string on the left to a cell width."""

    return f"{' ' * max(0, width - cell_len(value))}{value}"


def format_bytes(value: int | None) -> str:
    """Format bytes with compact binary units for the size column."""

    if value is None:
        return "—"
    if value < 1024:
        return f"{value} B"
    units = ("KiB", "MiB", "GiB", "TiB", "PiB")
    amount = float(value)
    for unit in units:
        amount /= 1024
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}"
    return f"{value} B"


def format_ratio(ratio: float | None) -> str:
    """Format a disk-usage ratio as a percentage."""

    if ratio is None:
        return "—"
    return f"{ratio * 100:.1f}%"


@dataclass(frozen=True, slots=True)
class BarScales:
    """Keep bar normalization separate for each result metric source."""

    compsize_maximum: int
    estimate_maximum: int
    ntfs_maximum: int = 0

    @classmethod
    def from_records(cls, records: Iterable[DirectoryRecord]) -> BarScales:
        """Calculate independent maxima from complete rows."""

        compsize_maximum = 0
        estimate_maximum = 0
        ntfs_maximum = 0
        for record in records:
            result = record.result
            if result.state is not ScanState.COMPLETE:
                continue
            size = max(
                result.uncompressed_bytes or 0,
                result.disk_usage_bytes or 0,
            )
            if result.is_ntfs:
                ntfs_maximum = max(ntfs_maximum, size)
            elif result.is_estimate:
                estimate_maximum = max(estimate_maximum, size)
            else:
                compsize_maximum = max(compsize_maximum, size)
        return cls(compsize_maximum, estimate_maximum, ntfs_maximum)

    def maximum_for(self, result: ScanResult) -> int:
        """Return the scale for the result's metric source."""

        if result.is_ntfs:
            return self.ntfs_maximum
        return self.estimate_maximum if result.is_estimate else self.compsize_maximum

    def include(self, result: ScanResult) -> BarScales:
        """Return scales that include one complete result, if present."""

        if result.state is not ScanState.COMPLETE:
            return self
        size = max(
            result.uncompressed_bytes or 0,
            result.disk_usage_bytes or 0,
        )
        if result.is_ntfs:
            return BarScales(
                self.compsize_maximum,
                self.estimate_maximum,
                max(self.ntfs_maximum, size),
            )
        if result.is_estimate:
            return BarScales(
                self.compsize_maximum,
                max(self.estimate_maximum, size),
                self.ntfs_maximum,
            )
        return BarScales(
            max(self.compsize_maximum, size),
            self.estimate_maximum,
            self.ntfs_maximum,
        )


@dataclass(frozen=True, slots=True)
class ThemeStyles:
    """Rich styles resolved from Textual's semantic theme colors."""

    success: Style
    warning: Style
    error: Style

    @classmethod
    def from_theme(cls, theme: Theme) -> ThemeStyles:
        """Resolve success, warning, and error colors with Textual fallbacks."""

        colors = theme.to_color_system()
        primary = colors.primary
        secondary = colors.secondary or primary

        def semantic_style(name: str, color: Color) -> Style:
            """Apply a theme variable override when Rich can represent it."""

            override = theme.variables.get(name)
            if override is not None:
                try:
                    color = Color.parse(override)
                except ColorParseError:
                    # Context-dependent CSS colors have no Rich Text equivalent.
                    pass
            return Style(color=color.rich_color)

        return cls(
            success=semantic_style("success", colors.success or secondary),
            warning=semantic_style("warning", colors.warning or primary),
            error=semantic_style("error", colors.error or secondary),
        )


def render_bar(
    result: ScanResult,
    maximum_size: int,
    width: int,
    *,
    theme_styles: ThemeStyles | None = None,
) -> Text:
    """Render allocated usage in text color and savings in the theme style."""

    bar = Text()
    if width <= 0:
        return bar
    if (
        result.state is ScanState.COMPLETE
        and result.uncompressed_bytes is not None
        and result.disk_usage_bytes is not None
    ):
        if maximum_size <= 0:
            bar.append(" " * width)
            return bar
        logical_fraction = max(0.0, result.uncompressed_bytes / maximum_size)
        disk_fraction = max(0.0, result.disk_usage_bytes / maximum_size)
        logical_cells = min(width, round(width * logical_fraction))
        disk_cells = min(width, round(width * disk_fraction))
        bar.append("▓" * disk_cells)
        bar.append(
            "▒" * max(0, logical_cells - disk_cells),
            style=(
                theme_styles.success
                if theme_styles is not None
                else DEFAULT_BAR_SAVINGS_STYLE
            ),
        )
        bar.append(" " * max(0, width - max(logical_cells, disk_cells)))
        return bar
    if result.state is ScanState.UNAVAILABLE:
        bar.append("·" * width, style="dim")
        return bar
    if result.state is ScanState.ERROR:
        bar.append(
            "!" * width,
            style=theme_styles.error if theme_styles is not None else "red",
        )
    else:
        bar.append("·" * width, style="dim")
    return bar
