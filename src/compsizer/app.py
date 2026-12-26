# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Textual application."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from collections.abc import Coroutine, Sequence
from pathlib import Path
from typing import Any, ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, Vertical
from textual.css.query import NoMatches
from textual.theme import Theme
from textual.widget import MountError
from textual.widgets import (
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Static,
    Tree,
)
from textual.widgets.tree import TreeNode

from compsizer.browser import BrowserModel, ResultCache, ScanManager
from compsizer.compsize import CompsizeRunner
from compsizer.filesystem import FilesystemDetector, enumerate_directories
from compsizer.models import (
    DEFAULT_CONCURRENCY,
    DirectoryListing,
    DirectoryRecord,
    EntryKind,
    ScanJob,
    ScanResult,
    ScanRunner,
    ScanState,
    absolute_child_path,
    path_key,
)
from compsizer.rendering import BarScales, ThemeStyles, _take_cells
from compsizer.screens import (
    AboutScreen,
    ElevatedScanPrompt,
    GoToPathScreen,
    HelpScreen,
    ScanDetailsScreen,
)
from compsizer.widgets import DirectoryColumnHeader, DirectoryListView, DirectoryRow
from compsizer.windows import WindowsScanRunner

LOGGER = logging.getLogger("compsizer")

DIRECTORY_PAGE_SIZE = 100


TREE_CHILD_LIMIT = 100


ROW_REFRESH_DELAY = 0.02


APP_CSS = """
Screen {
    layout: vertical;
}
#main {
    height: 1fr;
    layout: horizontal;
}
#tree-pane {
    width: 30%;
    min-width: 24;
    border: solid $panel;
}
#content-pane {
    width: 70%;
    min-width: 42;
    border: solid $panel;
}
.pane-title {
    height: 1;
    padding: 0 1;
    text-style: bold;
}
#tree-host {
    height: 1fr;
}
#directory-tree {
    height: 1fr;
}
#path-label {
    height: 1;
    padding: 0 1;
    text-style: bold;
    overflow-x: hidden;
    text-overflow: ellipsis;
}
#column-label {
    height: 1;
    padding: 0;
    color: $text-muted;
}
#directory-list {
    height: 1fr;
    scrollbar-size: 1 1;
}
.directory-row {
    width: 1fr;
    height: 1;
}
#empty-label {
    height: auto;
    padding: 0 1;
    color: $text-muted;
}
#status {
    height: 2;
    padding: 0 1;
    color: $text-muted;
}
ListItem {
    height: 1;
    padding: 0;
}
ListItem.-highlight {
    background: $boost;
}
Footer {
    height: 1;
}
"""


class CompsizerApp(App[None]):
    """Textual application for immediate directory browsing."""

    TITLE = "compsizer"
    CSS = APP_CSS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit_app", "Quit"),
        Binding("pageup", "previous_page", "Previous page", priority=True),
        Binding("pagedown", "next_page", "Next page", priority=True),
        Binding("up", "move_up", "Move up"),
        Binding("k", "move_up", "Move up", show=False),
        Binding("down", "move_down", "Move down"),
        Binding("j", "move_down", "Move down", show=False),
        Binding("home", "move_home", "First row", key_display="Home", priority=True),
        Binding("end", "move_end", "Last row", key_display="End", priority=True),
        Binding("enter", "open_selected", "Open", key_display="Enter"),
        Binding("l", "open_selected", "Open", show=False),
        Binding("backspace", "go_parent", "Parent", key_display="Backspace"),
        Binding("h", "go_parent", "Parent", show=False),
        Binding("tab", "focus_next", "Focus", key_display="Tab"),
        Binding("s", "toggle_sort", "Sort"),
        Binding("c", "toggle_cache", "Cache"),
        Binding("r", "refresh_view", "Refresh"),
        Binding("g", "go_to_path", "Go to path"),
        Binding("i", "show_details", "Details"),
        Binding("a", "show_about", "About", show=False),
        Binding("?", "show_help", "Help"),
    ]

    def __init__(self, initial_path: Path, runner: ScanRunner | None = None) -> None:
        super().__init__()
        self.cache = ResultCache()
        self.model = BrowserModel(initial_path, self.cache)
        self.runner = (
            runner
            if runner is not None
            else (
                WindowsScanRunner()
                if os.name == "nt"
                else CompsizeRunner(
                    authorization_callback=self._authorize_elevated_scans
                )
            )
        )
        self.manager = ScanManager(self.runner, self._on_scan_update)
        if isinstance(self.runner, WindowsScanRunner):
            self._supported_filesystem_type: str | None = "NTFS"
        elif isinstance(self.runner, CompsizeRunner):
            self._supported_filesystem_type = "btrfs"
        else:
            self._supported_filesystem_type = None
        self._current_filesystem_type: str | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._view_load_task: asyncio.Task[Any] | None = None
        self._tree_reveal_task: asyncio.Task[Any] | None = None
        self._tree_loaded: set[str] = set()
        self._tree_loading: dict[str, int] = {}
        self._tree_generations: dict[str, int] = {}
        self._row_items: dict[str, ListItem] = {}
        self._row_widgets: dict[str, DirectoryRow] = {}
        self._row_render_lock = asyncio.Lock()
        self._row_refresh_task: asyncio.Task[Any] | None = None
        self._row_refresh_pending = False
        self._page_index = 0
        self._bar_scales = BarScales(0, 0)
        self._row_styles_theme: Theme | None = None
        self._row_styles: ThemeStyles | None = None
        self._scan_priority_task: asyncio.Task[Any] | None = None
        self._scan_priority_pending = False
        self._file_scan_tasks: dict[str, asyncio.Task[Any]] = {}
        self._file_scan_slots = asyncio.Semaphore(DEFAULT_CONCURRENCY)
        self._startup_notices: list[str] = []
        self._ui_ready = False
        self._shutting_down = False

    def compose(self) -> ComposeResult:
        """Compose the two-pane browser layout."""

        yield Header()
        with Horizontal(id="main"):
            with Vertical(id="tree-pane"):
                yield Label("Directories", classes="pane-title")
                with Container(id="tree-host"):
                    yield Tree(
                        self._tree_label(self.model.current_path),
                        data=self.model.current_path,
                        id="directory-tree",
                    )
            with Vertical(id="content-pane"):
                yield Label(str(self.model.current_path), id="path-label")
                if isinstance(self.runner, WindowsScanRunner):
                    ratio_label = "Stored/Logical"
                    size_label = "Logical Size"
                else:
                    ratio_label = "Used/Ratio"
                    size_label = "Size"
                yield DirectoryColumnHeader(ratio_label, size_label)
                yield DirectoryListView(id="directory-list")
                yield Static("", id="empty-label")
                yield Static("", id="status")
        yield Footer()

    async def on_mount(self) -> None:
        """Start background services and load the initial directory."""

        self._ui_ready = True
        self._track(self._initialize())

    async def on_unmount(self) -> None:
        """Stop directory loading and scan workers before exit."""

        self._shutting_down = True
        self._ui_ready = False
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.manager.close()

    async def _initialize(self) -> None:
        """Start the scan manager and schedule initial filesystem work."""

        initial_path = self.model.current_path
        await self.manager.start()
        if self._shutting_down:
            return
        self._navigate_to(initial_path)
        if self._shutting_down:
            return
        tree = self.query_one("#directory-tree", Tree)
        tree.root.expand()
        self._track(self._load_tree_children(tree.root))
        self.set_focus(self.query_one("#directory-list", ListView))
        self._track(self._check_startup_environment(initial_path))

    async def _check_startup_environment(self, initial_path: Path) -> None:
        """Check optional scanner access without delaying initial navigation."""

        if os.name != "nt":
            mountinfo = await asyncio.to_thread(FilesystemDetector.read_mountinfo)
            if self._shutting_down:
                return
            if mountinfo is not None:
                filesystem_type = FilesystemDetector.filesystem_type(
                    initial_path,
                    mountinfo,
                )
                if (
                    filesystem_type is not None
                    and filesystem_type.casefold() != "btrfs"
                ):
                    self._startup_notices.append(
                        f"Initial path is on {filesystem_type}; Btrfs child mounts can "
                        "still be browsed."
                    )
        if isinstance(self.runner, CompsizeRunner):
            executable = await asyncio.to_thread(shutil.which, self.runner.executable)
            if executable is None:
                self._startup_notices.append(
                    "compsize was not found in PATH; compression statistics are unavailable."
                )
        self._update_status()

    def _track(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Track an application task for clean shutdown."""

        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_finished)
        return task

    def _task_finished(self, task: asyncio.Task[Any]) -> None:
        """Remove a task and report unexpected background failures."""

        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            LOGGER.error(
                "Background application task failed", exc_info=task.exception()
            )

    def _navigate_to(self, path: Path, *, refresh: bool = False) -> None:
        """Change path and schedule loading without waiting for scans."""

        if self._shutting_down or not self._ui_ready:
            return
        if self._view_load_task is not None and not self._view_load_task.done():
            self._view_load_task.cancel()
        for task in tuple(self._file_scan_tasks.values()):
            task.cancel()
        self._file_scan_tasks.clear()
        view_id = self.model.begin_view(path, refresh=refresh)
        self._page_index = 0
        self._bar_scales = BarScales(0, 0)
        self._current_filesystem_type = None
        self._update_path_label()
        self._update_status("Enumerating directories…")
        self._view_load_task = self._track(self._load_view(view_id, path))
        if self._tree_reveal_task is not None and not self._tree_reveal_task.done():
            self._tree_reveal_task.cancel()
        self._tree_reveal_task = self._track(
            self._reveal_tree_path(path, refresh=refresh)
        )
        self._schedule_row_render()

    async def _load_view(self, view_id: int, path: Path) -> None:
        """Enumerate one view and submit its missing scans."""

        try:
            await self.manager.set_view(view_id, ())
            listing = await asyncio.to_thread(enumerate_directories, path)
        except asyncio.CancelledError:
            return
        except Exception as exc:  # pragma: no cover - worker boundary safeguard
            LOGGER.exception("Directory enumeration failed for %s", path)
            listing = DirectoryListing(
                path=path, error=f"Directory enumeration failed: {exc}"
            )
        if self._shutting_down or view_id != self.model.view_id:
            return
        self.model.set_listing(view_id, listing)
        self._bar_scales = BarScales.from_records(self.model.records.values())
        await self._render_rows()
        if self._shutting_down or not self._ui_ready:
            return
        self._update_status()
        requests = self.model.requests_for_missing_results(self._visible_paths())
        await self.manager.set_view(view_id, requests)
        if self._shutting_down or not self._ui_ready:
            return
        try:
            filesystem_type = await asyncio.to_thread(
                self._filesystem_type_for_path,
                path,
            )
        except asyncio.CancelledError:
            return
        if self._shutting_down or view_id != self.model.view_id:
            return
        if filesystem_type != self._current_filesystem_type:
            self._current_filesystem_type = filesystem_type
            self._schedule_row_render()
        normalized_filesystem = (
            filesystem_type.casefold() if filesystem_type is not None else None
        )
        supports_file_scans = (
            isinstance(self.runner, CompsizeRunner) and normalized_filesystem == "btrfs"
        ) or (
            isinstance(self.runner, WindowsScanRunner)
            and normalized_filesystem == "ntfs"
        )
        if not supports_file_scans:
            self.model.mark_file_scans_unavailable()
            self._schedule_row_render()
        else:
            self._schedule_file_scans(view_id)

    def _filesystem_type_for_path(self, path: Path) -> str | None:
        """Read the filesystem type for the active platform and scanner."""

        if isinstance(self.runner, WindowsScanRunner):
            try:
                return self.runner.file_api.filesystem_type(path)
            except OSError as exc:
                LOGGER.debug("Could not identify the filesystem for %s: %s", path, exc)
                return None
        if isinstance(self.runner, CompsizeRunner):
            return FilesystemDetector.filesystem_type_for_path(path)
        return None

    async def _on_scan_update(self, job: ScanJob, result: ScanResult) -> None:
        """Apply a scan update and refresh only the affected current view."""

        if self._shutting_down or not self._ui_ready:
            return
        changed = self.model.apply_scan_update(job, result)
        if changed:
            self._bar_scales = self._bar_scales.include(result)
            self._schedule_row_render()
        self._schedule_file_scans(job.view_id)
        self._update_status()

    async def _authorize_elevated_scans(self, command: Sequence[str]) -> bool:
        """Confirm root scans and let sudo prompt while the TUI is suspended."""

        if self._shutting_down or not self._ui_ready:
            return False

        result: asyncio.Future[bool | None] = asyncio.get_running_loop().create_future()

        def set_result(value: bool | None) -> None:
            """Receive the consent screen result."""

            if not result.done():
                result.set_result(value)

        prompt = ElevatedScanPrompt()
        self.push_screen(prompt, callback=set_result)
        try:
            approved = await result
        except asyncio.CancelledError:
            if self.screen is prompt:
                self.pop_screen()
            raise
        if not approved:
            return False

        try:
            with self.suspend():
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=None,
                    stdout=subprocess.DEVNULL,
                )
                try:
                    await process.wait()
                except asyncio.CancelledError:
                    if process.returncode is None:
                        process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=1.0)
                    except TimeoutError:
                        if process.returncode is None:
                            process.kill()
                        await process.wait()
                    raise
        except (OSError, SuspendNotSupported) as exc:
            LOGGER.warning("Unable to authorize elevated compsize scans: %s", exc)
            return False
        return process.returncode == 0

    async def _render_rows(self) -> None:
        """Update row widgets in place and move only rows that changed order."""

        if self._shutting_down or not self._ui_ready:
            return
        async with self._row_render_lock:
            try:
                list_view = self.query_one("#directory-list", ListView)
            except NoMatches:
                return
            while not list_view.is_attached:
                if self._shutting_down or not self._ui_ready:
                    return
                await asyncio.sleep(0)
            if self._shutting_down or not self._ui_ready:
                return
            all_records = self.model.sorted_records()
            if self.model.selected_path is not None:
                selected_key = path_key(self.model.selected_path)
                selected_global_index = next(
                    (
                        index
                        for index, record in enumerate(all_records)
                        if path_key(record.entry.path) == selected_key
                    ),
                    None,
                )
                if selected_global_index is not None:
                    self._page_index = selected_global_index // DIRECTORY_PAGE_SIZE
            page_count = max(
                1,
                (len(all_records) + DIRECTORY_PAGE_SIZE - 1) // DIRECTORY_PAGE_SIZE,
            )
            self._page_index = max(0, min(page_count - 1, self._page_index))
            page_start = self._page_index * DIRECTORY_PAGE_SIZE
            records = all_records[page_start : page_start + DIRECTORY_PAGE_SIZE]
            records_by_key = {path_key(record.entry.path): record for record in records}
            bar_scales = self._bar_scales

            stale_keys = set(self._row_items) - set(records_by_key)
            for key in stale_keys:
                item = self._row_items.pop(key)
                self._row_widgets.pop(key, None)
                if item.is_attached:
                    await item.remove()

            new_items: list[ListItem] = []
            for key, record in records_by_key.items():
                row = self._row_widgets.get(key)
                filesystem_badge = self._filesystem_badge(record)
                if row is None:
                    row = DirectoryRow(record, bar_scales, filesystem_badge)
                    self._row_widgets[key] = row
                    item = ListItem(row)
                    self._row_items[key] = item
                    new_items.append(item)
                else:
                    row.update_record(record, bar_scales, filesystem_badge)

            if new_items:
                try:
                    await list_view.mount(*new_items)
                except MountError:
                    if self._shutting_down or not list_view.is_attached:
                        return
                    raise
            if self._shutting_down or not self._ui_ready:
                return

            desired_items = [
                self._row_items[path_key(record.entry.path)] for record in records
            ]
            for _attempt in range(3):
                current_items = [
                    child for child in list_view.children if isinstance(child, ListItem)
                ]
                if len(current_items) == len(desired_items) and all(
                    item in current_items for item in desired_items
                ):
                    break
                await asyncio.sleep(0)
            else:
                self._schedule_row_render()
                return
            for index, desired_item in enumerate(desired_items):
                if current_items[index] is desired_item:
                    continue
                current_index = current_items.index(desired_item)
                list_view.move_child(desired_item, before=current_items[index])
                current_items.insert(index, current_items.pop(current_index))

            selected_index: int | None = None
            if self.model.selected_path is not None:
                selected_key = path_key(self.model.selected_path)
                if selected_key in self._row_items:
                    selected_index = next(
                        (
                            index
                            for index, record in enumerate(records)
                            if path_key(record.entry.path) == selected_key
                        ),
                        None,
                    )
            if list_view.index != selected_index:
                list_view.index = selected_index
            for index, item in enumerate(current_items):
                item.highlighted = index == selected_index
            try:
                empty_label = self.query_one("#empty-label", Static)
            except NoMatches:
                return
            if records:
                empty_label.update("")
            elif self.model.listing_error:
                empty_label.update("No entries available.")
            else:
                empty_label.update("No child entries.")
            # Sorting can bring unmeasured files onto the page without a page action.
            if any(
                record.entry.kind is EntryKind.FILE
                and record.result.state is ScanState.PENDING
                for record in records
            ):
                self._schedule_file_scans(self.model.view_id)
            self._update_status()

    def _schedule_file_scans(self, view_id: int) -> None:
        """Queue visible file measurements after directory scans finish."""

        if (
            view_id != self.model.view_id
            or self._current_filesystem_type is None
            or self._shutting_down
        ):
            return
        filesystem_type = self._current_filesystem_type.casefold()
        can_scan_btrfs = (
            isinstance(self.runner, CompsizeRunner) and filesystem_type == "btrfs"
        )
        can_scan_ntfs = (
            isinstance(self.runner, WindowsScanRunner) and filesystem_type == "ntfs"
        )
        if not (can_scan_btrfs or can_scan_ntfs):
            return
        if any(
            record.entry.kind is EntryKind.DIRECTORY
            and record.result.state in {ScanState.PENDING, ScanState.RUNNING}
            for record in self.model.records.values()
        ):
            return
        start = self._page_index * DIRECTORY_PAGE_SIZE
        page = self.model.sorted_records()[start : start + DIRECTORY_PAGE_SIZE]
        started_scan = False
        for record in page:
            if record.entry.kind is not EntryKind.FILE:
                continue
            key = path_key(record.entry.path)
            if (
                record.result.state is not ScanState.PENDING
                or key in self._file_scan_tasks
            ):
                continue
            running_record = self.model.start_file_scan(record.entry.path)
            if running_record is None:
                continue
            task = self._track(self._scan_file(view_id, running_record))
            self._file_scan_tasks[key] = task
            task.add_done_callback(
                lambda completed, file_key=key: self._file_scan_finished(
                    file_key, completed
                )
            )
            started_scan = True
        if started_scan:
            self._schedule_row_render()

    def _file_scan_finished(self, key: str, task: asyncio.Task[Any]) -> None:
        """Remove a completed task without removing a newer task for that path."""

        if self._file_scan_tasks.get(key) is task:
            self._file_scan_tasks.pop(key)

    async def _scan_file(self, view_id: int, record: DirectoryRecord) -> None:
        """Measure one visible file without blocking directory navigation."""

        async with self._file_scan_slots:
            if view_id != self.model.view_id or self._shutting_down:
                return
            if isinstance(self.runner, CompsizeRunner):
                result = await self.runner.scan(record.entry.path)
            elif isinstance(self.runner, WindowsScanRunner):
                result = await self.runner.scan_file(record.entry.path)
            else:
                return
        if view_id != self.model.view_id or self._shutting_down:
            return
        if isinstance(self.runner, CompsizeRunner):
            try:
                metadata = record.entry.path.stat(follow_symlinks=False)
            except OSError as exc:
                result = ScanResult.error_result(
                    record.entry.path, f"Could not verify file after scanning: {exc}"
                )
            else:
                if not record.entry.matches_file_identity(metadata):
                    result = ScanResult.error_result(
                        record.entry.path,
                        "File changed during measurement; refresh to scan it again.",
                    )
        changed = self.model.apply_scan_update(
            ScanJob(0, record.entry.path, view_id, 0),
            result,
            cache_result=False,
        )
        if changed:
            self._bar_scales = self._bar_scales.include(result)
            self._schedule_row_render()
            self._update_status()

    def _filesystem_badge(self, record: DirectoryRecord) -> str | None:
        """Return a compact label for a link or a different filesystem."""

        result = record.result
        if result.is_reparse_point:
            return "link"
        filesystem_type = result.filesystem_type
        if filesystem_type is None:
            return None
        filesystem_key = filesystem_type.casefold()
        differs_from_current = (
            self._current_filesystem_type is not None
            and filesystem_key != self._current_filesystem_type.casefold()
        )
        is_unsupported = (
            self._supported_filesystem_type is not None
            and filesystem_key != self._supported_filesystem_type.casefold()
        )
        return filesystem_type if differs_from_current or is_unsupported else None

    def theme_styles_for_rows(self) -> ThemeStyles:
        """Reuse Rich styles until Textual selects a different theme."""

        theme = self.current_theme
        if theme is not self._row_styles_theme or self._row_styles is None:
            self._row_styles = ThemeStyles.from_theme(theme)
            self._row_styles_theme = theme
        return self._row_styles

    def _schedule_row_render(self) -> None:
        """Coalesce rapid scan updates into one short UI refresh window."""

        if self._shutting_down or not self._ui_ready:
            return
        self._row_refresh_pending = True
        if self._row_refresh_task is None or self._row_refresh_task.done():
            self._row_refresh_task = self._track(self._flush_row_renders())

    async def _flush_row_renders(self) -> None:
        """Apply pending row updates after a small batching delay."""

        while self._row_refresh_pending:
            self._row_refresh_pending = False
            await asyncio.sleep(ROW_REFRESH_DELAY)
            await self._render_rows()

    def _visible_paths(self) -> set[Path]:
        """Return paths of rows currently visible in the right pane."""

        if self._shutting_down or not self._ui_ready:
            return set()
        try:
            list_view = self.query_one("#directory-list", DirectoryListView)
        except NoMatches:
            return set()
        paths: set[Path] = set()
        for item in list_view.displayed_and_visible_children:
            if not isinstance(item, ListItem):
                continue
            row = next(iter(item.query(DirectoryRow)), None)
            if row is not None:
                paths.add(row.record.entry.path)
        return paths

    def _schedule_scan_priority_update(self) -> None:
        """Coalesce viewport changes before reprioritizing pending scans."""

        if self._shutting_down or not self._ui_ready:
            return
        self._scan_priority_pending = True
        if self._scan_priority_task is None or self._scan_priority_task.done():
            self._scan_priority_task = self._track(self._flush_scan_priority_updates())

    async def _flush_scan_priority_updates(self) -> None:
        """Update pending priorities without removing any current-view work."""

        while self._scan_priority_pending:
            self._scan_priority_pending = False
            await asyncio.sleep(ROW_REFRESH_DELAY)
            if self._shutting_down or not self._ui_ready:
                return
            requests = self.model.requests_for_missing_results(self._visible_paths())
            await self.manager.set_view(self.model.view_id, requests)

    def _set_list_selection(
        self,
        list_view: ListView,
        index: int | None,
        *,
        ensure_visible: bool,
    ) -> None:
        """Set a list cursor and optionally move the viewport to it."""

        items = [child for child in list_view.children if isinstance(child, ListItem)]
        if not items:
            list_view.index = None
            return
        requested_index = (
            len(items) - 1 if index is not None and index < 0 else index or 0
        )
        target_index = max(0, min(len(items) - 1, requested_index))
        list_view.index = target_index
        for item_index, item in enumerate(items):
            item.highlighted = item_index == target_index
        self._select_highlighted_list_item(list_view)
        if ensure_visible:
            list_view.scroll_to_widget(
                items[target_index],
                animate=False,
                force=True,
                immediate=True,
            )

    def _select_highlighted_list_item(self, list_view: ListView) -> None:
        """Synchronize model selection with the list's current item."""

        item = list_view.highlighted_child
        if item is None:
            return
        row = next(iter(item.query(DirectoryRow)), None)
        if row is None:
            return
        self.model.select(row.record.entry.path)
        self._schedule_scan_priority_update()
        self._update_status()

    def _update_path_label(self) -> None:
        """Update the current path and sort indicators."""

        if self._shutting_down or not self._ui_ready:
            return
        try:
            label = self.query_one("#path-label", Label)
        except NoMatches:
            return
        label.update(
            Text(
                f"{self.model.current_path}  ·  sort: {self.model.sort_mode.value}  ·  "
                f"cache: {'on' if self.cache.enabled else 'off'}",
                overflow="ellipsis",
                no_wrap=True,
            )
        )

    def _update_status(self, transient: str | None = None) -> None:
        """Update the concise status and error area."""

        if self._shutting_down or not self._ui_ready:
            return
        try:
            status = self.query_one("#status", Static)
        except NoMatches:
            return
        if transient:
            status.update(Text(transient))
            return
        counts = self.model.state_counts
        page_count = max(
            1,
            (len(self.model.records) + DIRECTORY_PAGE_SIZE - 1) // DIRECTORY_PAGE_SIZE,
        )
        parts = [
            f"complete {counts[ScanState.COMPLETE]}",
            f"running {counts[ScanState.RUNNING]}",
            f"pending {counts[ScanState.PENDING]}",
            f"errors {counts[ScanState.ERROR]}",
            f"page {self._page_index + 1}/{page_count}",
            f"{len(self.model.records)} entries",
        ]
        if counts[ScanState.UNAVAILABLE]:
            parts.append(f"unavailable {counts[ScanState.UNAVAILABLE]}")
        parts.extend(self._startup_notices)
        if self.model.listing_error:
            parts.append(self.model.listing_error)
        elif self.model.listing_warning:
            parts.append(self.model.listing_warning)
        if self.model.selected_path is not None:
            selected = self.model.records.get(path_key(self.model.selected_path))
            if selected is not None:
                if selected.result.error:
                    parts.append(selected.result.error)
                if selected.result.warning and (
                    selected.result.is_ntfs or not selected.result.error
                ):
                    parts.append(selected.result.warning)
                if selected.result.ntfs_summary:
                    parts.append(selected.result.ntfs_summary)
        status_text = "  ".join(parts)
        content_width = max(1, status.size.width - 2)
        maximum_cells = content_width * 2
        if cell_len(status_text) > maximum_cells:
            status_text = f"{_take_cells(status_text, maximum_cells - 1)}…"
        status.update(Text(status_text))

    @staticmethod
    def _tree_label(path: Path) -> Text:
        """Return a safe tree label for a filesystem path."""

        return Text(path.name or str(path), no_wrap=True, overflow="ellipsis")

    def _invalidate_tree_subtree(self, path: Path) -> None:
        """Forget loaded tree nodes at or below ``path``."""

        root = Path(path_key(path))
        keys = (
            set(self._tree_loaded)
            | set(self._tree_loading)
            | set(self._tree_generations)
        )
        for key in keys:
            try:
                Path(key).relative_to(root)
            except ValueError:
                continue
            self._tree_loaded.discard(key)
            self._tree_generations[key] = self._tree_generations.get(key, 0) + 1
            self._tree_loading.pop(key, None)

    def _invalidate_all_tree_nodes(self) -> None:
        """Invalidate all loaded or active tree enumerations."""

        keys = (
            set(self._tree_loaded)
            | set(self._tree_loading)
            | set(self._tree_generations)
        )
        for key in keys:
            self._tree_generations[key] = self._tree_generations.get(key, 0) + 1
        self._tree_loaded.clear()
        self._tree_loading.clear()

    async def _load_tree_children(self, node: TreeNode[Any]) -> None:
        """Load one tree node's direct children without recursion."""

        if self._shutting_down or not self._ui_ready:
            return
        path = node.data
        if not isinstance(path, Path):
            return
        key = path_key(path)
        if key in self._tree_loaded or key in self._tree_loading:
            return
        generation = self._tree_generations.get(key, 0)
        self._tree_loading[key] = generation
        try:
            listing = await asyncio.to_thread(enumerate_directories, path)
            if (
                self._shutting_down
                or not self._ui_ready
                or self._tree_generations.get(key, 0) != generation
            ):
                return
            if listing.error is not None:
                LOGGER.warning(
                    "Unable to load tree children for %s: %s", path, listing.error
                )
                return
            node.remove_children()
            directories = tuple(
                entry for entry in listing.entries if entry.kind is EntryKind.DIRECTORY
            )
            entries = directories[:TREE_CHILD_LIMIT]
            for entry in entries:
                node.add(self._tree_label(entry.path), entry.path, allow_expand=True)
            omitted = len(directories) - len(entries)
            if omitted:
                node.add(
                    Text(
                        f"{omitted} more; use list pages",
                        no_wrap=True,
                        overflow="ellipsis",
                    ),
                    None,
                    allow_expand=False,
                )
            node.allow_expand = bool(directories)
            self._tree_loaded.add(key)
        finally:
            if self._tree_loading.get(key) == generation:
                self._tree_loading.pop(key, None)

    async def _reveal_tree_path(self, path: Path, *, refresh: bool = False) -> None:
        """Reveal a path and optionally reload its tree children."""

        if self._shutting_down or not self._ui_ready:
            return
        try:
            tree = self.query_one("#directory-tree", Tree)
        except NoMatches:
            return
        root = tree.root
        root_path = root.data
        if not isinstance(root_path, Path):
            return
        try:
            relative_parts = path.relative_to(root_path).parts
        except ValueError:
            root.set_label(self._tree_label(path))
            root.data = path
            self._invalidate_all_tree_nodes()
            root.remove_children()
            root.allow_expand = True
            tree.move_cursor(root)
            await self._load_tree_children(root)
            return

        node = root
        for part in relative_parts:
            await self._load_tree_children(node)
            if self._shutting_down or not self._ui_ready:
                return
            node_path = node.data
            if not isinstance(node_path, Path):
                return
            child = next(
                (
                    candidate
                    for candidate in node.children
                    if candidate.data == absolute_child_path(node_path, part)
                ),
                None,
            )
            if child is None:
                if refresh:
                    parent_path = node.data
                    if isinstance(parent_path, Path):
                        self._invalidate_tree_subtree(parent_path)
                        node.allow_expand = True
                        await self._load_tree_children(node)
                return
            node.expand()
            node = child
        if refresh:
            self._invalidate_tree_subtree(path)
            node.allow_expand = True
            await self._load_tree_children(node)
        tree.move_cursor(node)

    def _focused_tree_path(self) -> Path | None:
        """Return the highlighted tree path when the tree has focus."""

        focused = self.focused
        if isinstance(focused, Tree):
            node = focused.cursor_node
            if node is not None and isinstance(node.data, Path):
                return node.data
        return None

    def action_quit_app(self) -> None:
        """Exit the application."""

        self.exit()

    def action_previous_page(self) -> None:
        """Show the previous page of entries."""

        if isinstance(self.focused, Input):
            return
        self._change_page(-1)

    def action_next_page(self) -> None:
        """Show the next page of entries."""

        if isinstance(self.focused, Input):
            return
        self._change_page(1)

    def _change_page(self, delta: int) -> None:
        """Change pages and select the first entry on the new page."""

        if self._shutting_down or not self._ui_ready:
            return
        records = self.model.sorted_records()
        page_count = max(
            1,
            (len(records) + DIRECTORY_PAGE_SIZE - 1) // DIRECTORY_PAGE_SIZE,
        )
        target_page = max(0, min(page_count - 1, self._page_index + delta))
        if target_page == self._page_index:
            return
        self._page_index = target_page
        self._schedule_file_scans(self.model.view_id)
        page_start = target_page * DIRECTORY_PAGE_SIZE
        self.model.select(records[page_start].entry.path)
        self._schedule_row_render()
        self._schedule_scan_priority_update()
        self._update_status()

    def action_move_up(self) -> None:
        """Move the focused pane upward."""

        focused = self.focused
        if isinstance(focused, ListView):
            focused.action_cursor_up()
            self._select_highlighted_list_item(focused)
        elif isinstance(focused, Tree):
            focused.action_cursor_up()

    def action_move_down(self) -> None:
        """Move the focused pane downward."""

        focused = self.focused
        if isinstance(focused, ListView):
            focused.action_cursor_down()
            self._select_highlighted_list_item(focused)
        elif isinstance(focused, Tree):
            focused.action_cursor_down()

    def action_move_home(self) -> None:
        """Move the focused pane to its first item and reveal it."""

        focused = self.focused
        if isinstance(focused, Input):
            focused.action_home()
        elif isinstance(focused, ListView):
            self._set_list_selection(focused, 0, ensure_visible=True)
        elif isinstance(focused, Tree) and focused.last_line >= 0:
            focused.move_cursor_to_line(0, animate=False)

    def action_move_end(self) -> None:
        """Move the focused pane to its last item and reveal it."""

        focused = self.focused
        if isinstance(focused, Input):
            focused.action_end()
        elif isinstance(focused, ListView):
            self._set_list_selection(focused, -1, ensure_visible=True)
        elif isinstance(focused, Tree) and focused.last_line >= 0:
            focused.move_cursor_to_line(focused.last_line, animate=False)

    def action_open_selected(self) -> None:
        """Open the selected tree or directory-list path."""

        tree_path = self._focused_tree_path()
        if tree_path is not None:
            self._navigate_to(tree_path)
        elif self.model.selected_path is not None:
            record = self.model.records.get(path_key(self.model.selected_path))
            if record is not None and record.entry.kind is EntryKind.DIRECTORY:
                self._navigate_to(record.entry.path)

    def action_go_parent(self) -> None:
        """Open the parent directory unless already at the filesystem root."""

        parent = self.model.current_path.parent
        if parent != self.model.current_path:
            self._navigate_to(parent)

    def action_toggle_sort(self) -> None:
        """Cycle through the available row sorting modes."""

        self.model.sort_mode = self.model.sort_mode.toggled()
        self._schedule_file_scans(self.model.view_id)
        self._update_path_label()
        self._schedule_row_render()
        self._track(
            self.manager.set_view(
                self.model.view_id,
                self.model.requests_for_missing_results(self._visible_paths()),
            )
        )

    def action_toggle_cache(self) -> None:
        """Toggle cache use and restore retained values when enabled."""

        self.cache.set_enabled(not self.cache.enabled)
        self._update_path_label()
        if self.cache.enabled:
            for key, record in tuple(self.model.records.items()):
                cached = self.cache.get(record.entry.path)
                if cached is not None:
                    self.model.records[key] = DirectoryRecord(
                        record.entry, cached, record.ordinal
                    )
            requests = self.model.requests_for_missing_results(self._visible_paths())
            self._track(self.manager.set_view(self.model.view_id, requests))
        self._schedule_row_render()

    def action_refresh_view(self) -> None:
        """Re-enumerate and rescan the current directory."""

        if isinstance(self.runner, CompsizeRunner):
            self.runner.reset_privilege_decision()
        self._navigate_to(self.model.current_path, refresh=True)

    def action_go_to_path(self) -> None:
        """Open a prompt for direct navigation to a typed directory path."""

        self.push_screen(
            GoToPathScreen(self.model.current_path),
            callback=self._on_go_to_path_result,
        )

    def _on_go_to_path_result(self, path: Path | None) -> None:
        """Apply a validated path or refresh the view after cancellation."""

        if path is None:
            self._schedule_row_render()
            return
        self._navigate_to(path)

    def action_show_help(self) -> None:
        """Open the keyboard and semantics help screen."""

        self.push_screen(HelpScreen())

    def action_show_about(self) -> None:
        """Open the copyright and license information screen."""

        self.push_screen(AboutScreen())

    def action_show_details(self) -> None:
        """Show full details for the selected entry's measurements."""

        selected_path = self.model.selected_path
        record = (
            self.model.records.get(path_key(selected_path))
            if selected_path is not None
            else None
        )
        if record is None:
            self._update_status("Select an entry to show its details.")
            return
        self.push_screen(ScanDetailsScreen(record))

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        """Keep model selection attached to the highlighted path."""

        if event.item is None or event.item is not event.list_view.highlighted_child:
            return
        self._select_highlighted_list_item(event.list_view)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        """Enter the directory selected in the right pane."""

        row = next(iter(event.item.query(DirectoryRow)), None)
        if row is not None:
            self._navigate_to(row.record.entry.path)

    def on_directory_list_view_visibility_changed(
        self,
        _event: DirectoryListView.VisibilityChanged,
    ) -> None:
        """Prioritize rows after the right-pane viewport changes."""

        self._schedule_scan_priority_update()

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        """Load children after a tree node is expanded."""

        self._track(self._load_tree_children(event.node))

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        """Enter the directory selected in the left tree."""

        if isinstance(event.node.data, Path) and path_key(event.node.data) != path_key(
            self.model.current_path
        ):
            self._navigate_to(event.node.data)
