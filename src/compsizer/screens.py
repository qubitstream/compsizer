# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Modal dialogs."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Container, Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, ListItem, ListView, Static

from compsizer.filesystem import enumerate_directories
from compsizer.models import (
    DirectoryEntry,
    DirectoryListing,
    DirectoryRecord,
    PathSuggestionQuery,
    ScanState,
    absolute_child_path,
    path_key,
    path_suggestion_query,
)
from compsizer.rendering import format_bytes, format_ratio
from compsizer.windows import _scandir_path

LOGGER = logging.getLogger("compsizer")

PATH_SUGGESTION_LIMIT = 100


class HelpScreen(ModalScreen[None]):
    """Show keyboard and data-semantics help over the browser."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "Close", show=False),
        Binding("?", "close", "Close", show=False),
    ]

    CSS = """
    HelpScreen {
        align: center middle;
    }
    #help-dialog {
        width: 76;
        max-width: 92%;
        height: auto;
        max-height: 85%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #help-text {
        width: 1fr;
        height: auto;
    }
    """

    def compose(self) -> ComposeResult:
        """Compose the help dialog."""

        text = (
            "Compsizer controls\n\n"
            "Up/Down, j/k   Move selection\n"
            "Home/End        Select first/last row on page\n"
            "PageUp/Down     Change entry page\n"
            "Enter, l        Open selected directory\n"
            "Backspace, h    Open parent directory\n"
            "Tab             Change pane\n"
            "s               Cycle size / ratio / savings / name sorting\n"
            "c               Toggle result cache\n"
            "r               Refresh current directory and rescan\n"
            "g               Go to a path; search child names by substring\n"
            "i               Show selected row details\n"
            "a               Show About and license\n"
            "?               Show this help\n"
            "q               Quit\n\n"
            "The T column marks directories with D and files with F. File rows "
            "show logical size. On Btrfs, per-file compsize scans run after "
            "directory scans. On NTFS, per-file metadata scans also run after "
            "directory scans and report allocated size, compression, and sparse "
            "attributes. File and directory bars "
            "share the largest measured item as their scale. Btrfs file bars "
            "compare Disk Usage with Uncompressed extent bytes; hover for Disk "
            "Usage, Uncompressed, and Referenced values. NTFS file bars compare "
            "allocated and logical sizes. Scans start with the current page. "
            "Bar lengths can change as larger file results arrive.\n\n"
            "Size sorting keeps directories first. On Btrfs, directories sort by "
            "recursive uncompressed extent size and files by logical size. "
            "Ratio and savings sorts put rows without exact measurements after "
            "measured rows.\n\n"
            "Bars show disk usage (▓) in the text color and savings (▒) "
            "in the theme's success color. On Btrfs, "
            "directory rows show uncompressed extent bytes and file rows show "
            "logical size. On NTFS, file rows show logical size and their bars "
            "and Stored/Logical ratios compare allocated bytes with logical "
            "bytes. Flags use C for "
            "found compressed data, S for found NTFS sparse files, and ? when "
            "compression status is unknown. If neither C nor ? appears, a "
            "complete scan found no compressed data. NTFS counts appear in the "
            "selected-row status and tooltip. Sparse allocation can affect "
            "Stored/Logical, so that value is not a compression-only ratio. "
            "A filesystem label marks a different or unsupported filesystem; "
            "[link] marks an unmeasured directory reparse point.\n\n"
            "When elevated Btrfs scans are unavailable, du provides "
            "apparent-size and allocated-space estimates. A ~ marks estimated "
            "values in both numeric columns. Bars use separate scales for each "
            "source. These estimates are not Btrfs extent statistics. "
            "Independent Btrfs directory scans are not additive because "
            "reflinks and shared extents may overlap.\n\n"
            "Esc             Close help"
        )
        yield Container(Static(Text(text), id="help-text"), id="help-dialog")

    def action_close(self) -> None:
        """Close the help dialog."""

        self.dismiss(None)


class AboutScreen(ModalScreen[None]):
    """Show Compsizer's copyright and license information."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "Close", show=False),
    ]

    CSS = """
    AboutScreen {
        align: center middle;
    }
    #about-dialog {
        width: 72;
        max-width: 92%;
        height: auto;
        max-height: 85%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #about-text {
        width: 1fr;
        height: auto;
    }
    """

    def compose(self) -> ComposeResult:
        """Compose the About and license dialog."""

        text = (
            "Compsizer\n\n"
            "Copyright (C) 2026 Christoph Haunschmidt\n\n"
            "License: GNU General Public License v3.0 or later\n"
            "SPDX identifier: GPL-3.0-or-later\n\n"
            "The full license text is in LICENSE.\n\n"
            "Esc  Close"
        )
        yield Container(Static(Text(text), id="about-text"), id="about-dialog")

    def action_close(self) -> None:
        """Close the About dialog."""

        self.dismiss(None)


class PathPromptInput(Input):
    """Route arrow keys from the focused path field to its suggestions."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "suggestion_up", "Previous suggestion", show=False),
        Binding("down", "suggestion_down", "Next suggestion", show=False),
    ]

    def action_suggestion_up(self) -> None:
        """Move the owning prompt's suggestion selection upward."""

        if isinstance(self.screen, GoToPathScreen):
            self.screen.action_suggestion_up()

    def action_suggestion_down(self) -> None:
        """Move the owning prompt's suggestion selection downward."""

        if isinstance(self.screen, GoToPathScreen):
            self.screen.action_suggestion_down()


class PathSuggestionItem(ListItem):
    """Display one directory that can complete the path prompt."""

    def __init__(self, entry: DirectoryEntry) -> None:
        super().__init__(Static(Text(entry.name, no_wrap=True, overflow="ellipsis")))
        self.entry: DirectoryEntry = entry


class GoToPathScreen(ModalScreen[Path | None]):
    """Prompt for a directory path and suggest matching child directories."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel", show=False, priority=True),
        Binding("tab", "accept_suggestion", "Complete", show=False, priority=True),
    ]

    CSS = """
    GoToPathScreen {
        align: center middle;
    }
    #path-prompt-dialog {
        width: 88;
        max-width: 95%;
        height: 22;
        max-height: 85%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #path-prompt-title, #path-prompt-hint {
        height: 1;
    }
    #path-prompt-error, #path-suggestion-status {
        height: 1;
        overflow-x: hidden;
        overflow-y: hidden;
        text-overflow: ellipsis;
    }
    #path-prompt-error {
        color: $text-muted;
    }
    #path-prompt-error.is-error {
        color: $error;
    }
    #path-suggestion-status {
        color: $text-muted;
    }
    #path-suggestions {
        height: 1fr;
        min-height: 3;
    }
    #path-suggestions > ListItem.-highlight {
        color: $block-cursor-foreground;
        text-style: $block-cursor-text-style;
    }
    """

    def __init__(self, current_path: Path) -> None:
        super().__init__()
        self.current_path: Path = current_path
        self._query: PathSuggestionQuery = path_suggestion_query(
            str(current_path), current_path
        )
        self._requested_parent: Path | None = None
        self._cached_listing: DirectoryListing | None = None
        self._suggestion_changed: asyncio.Event = asyncio.Event()
        self._suggestion_task: asyncio.Task[None] | None = None
        self._validation_task: asyncio.Task[None] | None = None

    def compose(self) -> ComposeResult:
        """Compose the path entry, matching directories, and key hints."""

        with Vertical(id="path-prompt-dialog"):
            yield Label("Go to directory", id="path-prompt-title")
            yield PathPromptInput(
                value=str(self.current_path),
                placeholder="Absolute path or path relative to the current directory",
                id="goto-path-input",
            )
            yield Static("", id="path-prompt-error")
            yield Static("Matching child directories", id="path-suggestion-status")
            yield ListView(id="path-suggestions")
            yield Label(
                "Up/Down choose  Tab complete  Enter typed path  Esc cancel",
                id="path-prompt-hint",
            )

    async def on_mount(self) -> None:
        """Focus the input and start the single suggestion loader."""

        self._suggestion_task = asyncio.create_task(self._suggestion_worker())
        path_input = self.query_one("#goto-path-input", Input)
        path_input.focus()
        await self._refresh_suggestions(path_input.value)

    async def on_unmount(self) -> None:
        """Stop prompt-owned filesystem tasks when the prompt closes."""

        tasks = tuple(
            task
            for task in (self._suggestion_task, self._validation_task)
            if task is not None
        )
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def on_input_changed(self, event: Input.Changed) -> None:
        """Refresh matching names when the path text changes."""

        if event.input.id == "goto-path-input":
            await self._refresh_suggestions(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Start validating the typed path without blocking input handling."""

        if event.input.id == "goto-path-input":
            event.stop()
            if self._validation_task is None or self._validation_task.done():
                self._validation_task = asyncio.create_task(self._submit_path())

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Complete a suggestion selected with the mouse or Enter key."""

        if isinstance(event.item, PathSuggestionItem):
            event.stop()
            self._accept_entry(event.item.entry)

    def action_cancel(self) -> None:
        """Close the prompt without changing the current directory."""

        self.dismiss(None)

    def action_suggestion_up(self) -> None:
        """Move the suggestion cursor up without changing the path text."""

        self._move_suggestion(-1)

    def action_suggestion_down(self) -> None:
        """Move the suggestion cursor down without changing the path text."""

        self._move_suggestion(1)

    def action_accept_suggestion(self) -> None:
        """Replace the final path segment with the selected suggestion."""

        list_view = self.query_one("#path-suggestions", ListView)
        item = list_view.highlighted_child
        if isinstance(item, PathSuggestionItem):
            self._accept_entry(item.entry)

    def _move_suggestion(self, offset: int) -> None:
        """Choose an initial endpoint, then clamp movement to available items."""

        list_view = self.query_one("#path-suggestions", ListView)
        item_count = len(list_view.children)
        if not item_count:
            return
        if list_view.index is None:
            target_index = 0 if offset > 0 else item_count - 1
        else:
            target_index = max(0, min(item_count - 1, list_view.index + offset))
        list_view.index = target_index

    def _accept_entry(self, entry: DirectoryEntry) -> None:
        """Complete the current final path segment with one directory name."""

        path_input = self.query_one("#goto-path-input", Input)
        completed_value = f"{self._query.prefix}{entry.name}"
        path_input.value = completed_value
        path_input.cursor_position = len(completed_value)
        path_input.focus()

    def _set_path_message(self, message: str, *, is_error: bool = False) -> None:
        """Show prompt feedback with semantic styling for validation errors."""

        error_label = self.query_one("#path-prompt-error", Static)
        error_label.update(message)
        if is_error:
            error_label.add_class("is-error")
        else:
            error_label.remove_class("is-error")

    async def _refresh_suggestions(self, value: str) -> None:
        """Filter the cached parent listing or request its asynchronous load."""

        self._query = path_suggestion_query(value, self.current_path)
        self._set_path_message("")
        parent_path = self._query.parent_path
        if parent_path is None:
            self._requested_parent = None
            self._suggestion_changed.set()
            await self._clear_suggestions(
                "Add a divider after a UNC share to suggest its child directories."
            )
            return

        parent_key = path_key(parent_path)
        self._requested_parent = parent_path
        if (
            self._cached_listing is not None
            and path_key(self._cached_listing.path) == parent_key
        ):
            await self._render_listing(self._cached_listing)
            return

        self.query_one("#path-suggestion-status", Static).update(
            f"Loading directories in {parent_path}…"
        )
        await self._clear_suggestions()
        self._suggestion_changed.set()

    async def _suggestion_worker(self) -> None:
        """Load one parent at a time and coalesce changes to the requested path."""

        while True:
            await self._suggestion_changed.wait()
            self._suggestion_changed.clear()
            parent_path = self._requested_parent
            if parent_path is None:
                continue
            parent_key = path_key(parent_path)
            if (
                self._cached_listing is not None
                and path_key(self._cached_listing.path) == parent_key
            ):
                listing = self._cached_listing
            else:
                try:
                    listing = await asyncio.to_thread(
                        enumerate_directories,
                        parent_path,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - worker boundary
                    LOGGER.exception(
                        "Unable to load path suggestions from %s", parent_path
                    )
                    listing = DirectoryListing(
                        path=parent_path,
                        error=f"Cannot read directory {parent_path}: {exc}",
                    )
                self._cached_listing = listing

            if not self.is_mounted:
                return
            requested_parent = self._requested_parent
            if (
                requested_parent is not None
                and path_key(requested_parent) == parent_key
            ):
                await self._render_listing(listing)

    async def _render_listing(self, listing: DirectoryListing) -> None:
        """Filter and display directory names for the current path fragment."""

        if listing.error is not None:
            await self._clear_suggestions(listing.error)
            return
        fragment = self._query.fragment.casefold()
        matches: list[DirectoryEntry] = []
        match_count = 0
        for entry in listing.entries:
            if fragment not in entry.name.casefold():
                continue
            match_count += 1
            if len(matches) < PATH_SUGGESTION_LIMIT:
                matches.append(entry)
        list_view = self.query_one("#path-suggestions", ListView)
        selected_item = list_view.highlighted_child
        selected_path = (
            selected_item.entry.path
            if isinstance(selected_item, PathSuggestionItem)
            else None
        )
        existing_items = tuple(
            item for item in list_view.children if isinstance(item, PathSuggestionItem)
        )
        if tuple(path_key(item.entry.path) for item in existing_items) != tuple(
            path_key(entry.path) for entry in matches
        ):
            await list_view.clear()
            if matches:
                await list_view.mount(*(PathSuggestionItem(entry) for entry in matches))
        selected_index = (
            next(
                (
                    index
                    for index, entry in enumerate(matches)
                    if path_key(entry.path) == path_key(selected_path)
                ),
                None,
            )
            if selected_path is not None
            else None
        )
        if selected_index is None and matches:
            selected_index = 0
        list_view.index = selected_index

        if match_count > len(matches):
            status = (
                f"Showing first {len(matches)} of {match_count} matching directories"
            )
        else:
            noun = "directory" if match_count == 1 else "directories"
            status = f"{match_count} matching {noun}"
        self.query_one("#path-suggestion-status", Static).update(
            f"{status} in {listing.path}"
        )

    async def _clear_suggestions(self, status: str | None = None) -> None:
        """Remove stale suggestions and optionally show a listing status."""

        list_view = self.query_one("#path-suggestions", ListView)
        if list_view.children:
            await list_view.clear()
        list_view.index = None
        if status is not None:
            self.query_one("#path-suggestion-status", Static).update(status)

    async def _submit_path(self) -> None:
        """Validate the typed path without resolving symlinks or junctions."""

        path_input = self.query_one("#goto-path-input", Input)
        if not path_input.value:
            self._set_path_message("Enter a directory path.", is_error=True)
            return
        target_path = absolute_child_path(self.current_path, path_input.value)
        self._set_path_message("Checking directory…")
        validation_error: str | None = None
        try:
            is_directory = await asyncio.to_thread(
                os.path.isdir,
                _scandir_path(target_path),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - worker boundary safeguard
            LOGGER.exception("Unable to validate path %s", target_path)
            is_directory = False
            validation_error = f"Cannot check directory: {exc}"
        if not self.is_mounted:
            return
        if not is_directory:
            error_message = validation_error or (
                f"Not an accessible directory: {target_path}"
            )
            self._set_path_message(error_message, is_error=True)
            return
        self.dismiss(target_path)


class ScanDetailsScreen(ModalScreen[None]):
    """Show the selected row's scan result and full diagnostics."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "Close", show=False),
        Binding("i", "close", "Close", show=False),
    ]

    CSS = """
    ScanDetailsScreen {
        align: center middle;
    }
    #scan-details-dialog {
        width: 84;
        max-width: 92%;
        height: auto;
        max-height: 85%;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #scan-details-text {
        width: 1fr;
        height: auto;
    }
    """

    def __init__(self, record: DirectoryRecord) -> None:
        super().__init__()
        self.record: DirectoryRecord = record

    @staticmethod
    def _size_with_bytes(value: int) -> str:
        """Show a readable size and its exact, copyable byte count."""

        return f"{format_bytes(value)} ({value} bytes)"

    def compose(self) -> ComposeResult:
        """Compose filesystem, compression, size, and diagnostic details."""

        result = self.record.result
        details = [
            f"Scan details: {self.record.entry.name}",
            f"Path: {self.record.entry.path}",
            f"Status: {result.state.value}",
        ]
        if result.is_reparse_point:
            details.append("Filesystem: not resolved (directory reparse point)")
            details.append("Scan method: skipped")
        else:
            details.append(f"Filesystem: {result.filesystem_type or 'unknown'}")
            if result.scan_method is not None:
                method = result.scan_method.value
                if result.is_estimate:
                    method = f"{method} estimate"
                details.append(f"Scan method: {method}")
            elif result.state is ScanState.PENDING:
                details.append("Scan method: not started")
            elif result.state is ScanState.RUNNING:
                details.append("Scan method: running")
            elif result.state is ScanState.UNAVAILABLE:
                details.append("Scan method: unavailable")
            else:
                details.append("Scan method: unknown")
        details.append(f"Compression: {result.compression_status.value}")
        if result.files_scanned is not None:
            file_count_label = (
                "Unique files measured" if result.is_ntfs else "Files processed"
            )
            details.append(f"{file_count_label}: {result.files_scanned}")
        if result.disk_usage_bytes is not None:
            if result.is_ntfs:
                disk_label = "Allocated size"
            elif result.is_estimate:
                disk_label = "Allocated estimate"
            else:
                disk_label = "Disk usage"
            details.append(
                f"{disk_label}: {self._size_with_bytes(result.disk_usage_bytes)}"
            )
        if result.uncompressed_bytes is not None:
            if result.is_ntfs:
                size_label = "Logical size"
            elif result.is_estimate:
                size_label = "Apparent size estimate"
            else:
                size_label = "Uncompressed size"
            details.append(
                f"{size_label}: {self._size_with_bytes(result.uncompressed_bytes)}"
            )
        if result.ratio is not None:
            ratio_label = "Stored/logical ratio" if result.is_ntfs else "Ratio"
            details.append(f"{ratio_label}: {format_ratio(result.ratio)}")
        nonempty_type_stats = tuple(
            stats
            for stats in result.compression_type_stats
            if stats.disk_usage_bytes or stats.uncompressed_bytes
        )
        if nonempty_type_stats:
            details.append("Btrfs size by compression type:")
            for stats in nonempty_type_stats:
                details.append(
                    f"  {stats.type_name}: "
                    f"Disk usage {self._size_with_bytes(stats.disk_usage_bytes)}; "
                    "uncompressed "
                    f"{self._size_with_bytes(stats.uncompressed_bytes)}"
                )
        if result.ntfs_summary:
            details.append(result.ntfs_summary)
        if result.error:
            details.extend(("", "Error:", result.error))
        if result.warning:
            details.extend(("", "Warning:", result.warning))
        if not result.error and not result.warning:
            details.extend(("", "No warning or error was reported."))
        details.extend(("", "Esc or i: close"))
        yield Container(
            Static(Text("\n".join(details)), id="scan-details-text"),
            id="scan-details-dialog",
        )

    def action_close(self) -> None:
        """Close the scan details dialog."""

        self.dismiss(None)


class ElevatedScanPrompt(ModalScreen[bool]):
    """Ask whether to authorize elevated ``compsize`` scans."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "authorize", "Authorize", show=False),
        Binding("enter", "authorize", "Authorize", show=False, priority=True),
        Binding("n", "decline", "Continue without", show=False),
        Binding("escape", "decline", "Continue without", show=False),
    ]

    CSS = """
    ElevatedScanPrompt {
        align: center middle;
    }
    #elevated-dialog {
        width: 72;
        max-width: 92%;
        height: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    #elevated-text {
        width: 1fr;
        height: auto;
    }
    """

    def compose(self) -> ComposeResult:
        """Compose the one-time elevated-scan consent message."""

        text = (
            "compsize needs permission to read Btrfs extent data.\n\n"
            "Allow Compsizer to run compsize as root? Sudo may ask for your "
            "password, and your account must be allowed to run this command. "
            "Compsizer does not read or store the password.\n\n"
            "Y or Enter: authorize    N or Esc: continue without statistics"
        )
        yield Container(Static(text, id="elevated-text"), id="elevated-dialog")

    def action_authorize(self) -> None:
        """Confirm elevated scans."""

        self.dismiss(True)

    def action_decline(self) -> None:
        """Continue without elevated scans."""

        self.dismiss(False)
