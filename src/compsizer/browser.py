# Copyright (C) 2026 Christoph Haunschmidt
# SPDX-License-Identifier: GPL-3.0-or-later

"""Result cache, sorting, browser state, and scan scheduling."""

from __future__ import annotations

import asyncio
import heapq
import logging
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path

from compsizer.models import (
    DEFAULT_CONCURRENCY,
    DirectoryListing,
    DirectoryRecord,
    EntryKind,
    ScanJob,
    ScanRequest,
    ScanResult,
    ScanRunner,
    ScanState,
    SortMode,
    path_key,
)

LOGGER = logging.getLogger("compsizer")


class ResultCache:
    """Keep successful scan results in memory for one application run."""

    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled
        self._entries: dict[str, ScanResult] = {}

    @property
    def enabled(self) -> bool:
        """Return whether reads and writes to the cache are enabled."""

        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        """Enable or bypass the cache without deleting existing entries."""

        self._enabled = enabled

    def get(self, path: Path) -> ScanResult | None:
        """Return a cached complete result when cache use is enabled."""

        if not self._enabled:
            return None
        return self._entries.get(path_key(path))

    def put(self, result: ScanResult) -> None:
        """Store a complete result when cache use is enabled."""

        if self._enabled and result.state is ScanState.COMPLETE:
            self._entries[path_key(result.path)] = result

    def invalidate(self, paths: Iterable[Path]) -> None:
        """Remove cached results for the supplied paths."""

        for path in paths:
            self._entries.pop(path_key(path), None)

    def clear(self) -> None:
        """Remove all cached results."""

        self._entries.clear()

    def __len__(self) -> int:
        """Return the number of retained cache entries."""

        return len(self._entries)


def sort_records(
    records: Iterable[DirectoryRecord],
    mode: SortMode,
) -> list[DirectoryRecord]:
    """Sort records with known values first and unknown rows stable below."""

    def key(record: DirectoryRecord) -> tuple[int, object, str, str]:
        result = record.result
        name_key = record.entry.name.casefold()
        identity = path_key(record.entry.path)
        if mode is SortMode.NAME:
            return (0, name_key, "", identity)
        file_size = record.entry.logical_size
        if mode is SortMode.SIZE and record.entry.kind is EntryKind.FILE:
            if file_size is not None:
                return (0, -file_size, name_key, identity)
            return (3, record.ordinal, name_key, identity)
        if (
            mode is SortMode.SIZE
            and result.state is ScanState.COMPLETE
            and result.uncompressed_bytes is not None
        ):
            source_order = 2 if result.is_estimate else 1 if result.is_ntfs else 0
            return (source_order, -result.uncompressed_bytes, name_key, identity)
        if mode is SortMode.RATIO and result.state is ScanState.COMPLETE:
            ratio = result.ratio_fraction
            if ratio is not None:
                return (0, ratio, name_key, identity)
        if mode is SortMode.SAVINGS and result.state is ScanState.COMPLETE:
            savings = result.savings_bytes
            if savings is not None:
                return (0, -savings, name_key, identity)
        return (3, record.ordinal, name_key, identity)

    return sorted(
        records,
        key=lambda record: (record.entry.kind is EntryKind.FILE, key(record)),
    )


class BrowserModel:
    """Hold navigation, selection, cache, and current entry row state."""

    def __init__(self, initial_path: Path, cache: ResultCache) -> None:
        self.cache = cache
        self.current_path = initial_path
        self.sort_mode = SortMode.SIZE
        self.view_id = 0
        self.records: dict[str, DirectoryRecord] = {}
        self._state_counts: dict[ScanState, int] = {state: 0 for state in ScanState}
        self.listing_warning: str | None = None
        self.listing_error: str | None = None
        self.selected_path: Path | None = None
        self._selection_by_directory: dict[str, Path] = {}

    def begin_view(self, path: Path, *, refresh: bool = False) -> int:
        """Start a new view before any filesystem or subprocess work.

        A refresh invalidates cached statistics for ``path`` and its current
        direct child directories.
        """

        if self.selected_path is not None:
            self._selection_by_directory[path_key(self.current_path)] = (
                self.selected_path
            )
        if refresh:
            self.cache.invalidate(
                [path, *(record.entry.path for record in self.records.values())]
            )
        self.current_path = path
        self.view_id += 1
        self.records = {}
        self._state_counts = {state: 0 for state in ScanState}
        self.listing_warning = None
        self.listing_error = None
        self.selected_path = self._selection_by_directory.get(path_key(path))
        return self.view_id

    def set_listing(self, view_id: int, listing: DirectoryListing) -> list[ScanRequest]:
        """Apply a direct listing and return missing-statistics requests."""

        if view_id != self.view_id:
            return []
        self.records = {}
        self._state_counts = {state: 0 for state in ScanState}
        self.listing_warning = listing.warning
        self.listing_error = listing.error
        for ordinal, entry in enumerate(listing.entries):
            cached = self.cache.get(entry.path)
            result = cached if cached is not None else ScanResult.pending(entry.path)
            self.records[path_key(entry.path)] = DirectoryRecord(entry, result, ordinal)
            self._state_counts[result.state] += 1
        if (
            self.selected_path is None
            or path_key(self.selected_path) not in self.records
        ):
            ordered = self.sorted_records()
            self.selected_path = ordered[0].entry.path if ordered else None
        return self.requests_for_missing_results()

    def sorted_records(self) -> list[DirectoryRecord]:
        """Return current rows in the active sort order."""

        return sort_records(self.records.values(), self.sort_mode)

    def mark_file_scans_unavailable(self) -> None:
        """Mark file measurements unavailable for this filesystem."""

        for key, record in tuple(self.records.items()):
            if record.entry.kind is not EntryKind.FILE:
                continue
            if record.result.state is not ScanState.PENDING:
                continue
            self._state_counts[record.result.state] -= 1
            result = ScanResult.unavailable_result(
                record.entry.path,
                "Per-file measurements are unavailable on this filesystem.",
            )
            self._state_counts[result.state] += 1
            self.records[key] = DirectoryRecord(record.entry, result, record.ordinal)

    def start_file_scan(self, path: Path) -> DirectoryRecord | None:
        """Mark a current file row as running and return its record."""

        key = path_key(path)
        record = self.records.get(key)
        if record is None or record.entry.kind is not EntryKind.FILE:
            return None
        self._state_counts[record.result.state] -= 1
        result = ScanResult.running(path)
        self._state_counts[result.state] += 1
        updated = DirectoryRecord(record.entry, result, record.ordinal)
        self.records[key] = updated
        return updated

    def select(self, path: Path | None) -> None:
        """Select a current row by path identity."""

        if path is None or path_key(path) not in self.records:
            return
        self.selected_path = path
        self._selection_by_directory[path_key(self.current_path)] = path

    def move_selection(self, delta: int) -> None:
        """Move selection by ``delta`` rows while retaining path identity."""

        ordered = self.sorted_records()
        if not ordered:
            self.selected_path = None
            return
        if self.selected_path is None:
            self.select(ordered[0].entry.path)
            return
        current_key = path_key(self.selected_path)
        current_index = next(
            (
                index
                for index, record in enumerate(ordered)
                if path_key(record.entry.path) == current_key
            ),
            0,
        )
        target_index = max(0, min(len(ordered) - 1, current_index + delta))
        self.select(ordered[target_index].entry.path)

    def apply_scan_update(
        self,
        job: ScanJob,
        result: ScanResult,
        *,
        cache_result: bool = True,
    ) -> bool:
        """Apply a scan result, optionally retaining it in the path cache."""

        if cache_result:
            self.cache.put(result)
        if job.view_id != self.view_id:
            return False
        key = path_key(result.path)
        record = self.records.get(key)
        if record is None:
            return False
        self._state_counts[record.result.state] -= 1
        self._state_counts[result.state] += 1
        self.records[key] = DirectoryRecord(record.entry, result, record.ordinal)
        return True

    @property
    def state_counts(self) -> dict[ScanState, int]:
        """Return counts of current rows in each scan state."""

        return self._state_counts.copy()

    def requests_for_missing_results(
        self,
        visible_paths: Iterable[Path] = (),
    ) -> list[ScanRequest]:
        """Return pending and running scans, prioritizing visible rows.

        Error rows remain visible until a refresh or navigation starts a new
        view. Running rows stay in the request set so view updates do not
        cancel their active work.
        """

        ordered = self.sorted_records()
        visible_keys = {path_key(path) for path in visible_paths}
        selected_key = path_key(self.selected_path) if self.selected_path else None
        offscreen_start = len(ordered)
        requests: list[ScanRequest] = []
        for index, record in enumerate(ordered):
            if record.entry.kind is EntryKind.FILE:
                continue
            if record.result.state in {
                ScanState.COMPLETE,
                ScanState.ERROR,
                ScanState.UNAVAILABLE,
            }:
                continue
            key = path_key(record.entry.path)
            if key == selected_key:
                priority = -1
            elif key in visible_keys:
                priority = index
            else:
                priority = offscreen_start + index
            requests.append(ScanRequest(record.entry.path, self.view_id, priority))
        return requests


ScanCallback = Callable[[ScanJob, ScanResult], Awaitable[None]]


class ScanManager:
    """Schedule a bounded number of scans and discard obsolete queued work."""

    def __init__(
        self,
        runner: ScanRunner,
        callback: ScanCallback,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        if concurrency < 1:
            raise ValueError("Scan concurrency must be at least one.")
        self.runner = runner
        self.callback = callback
        self.concurrency = concurrency
        self._condition = asyncio.Condition()
        self._pending: dict[str, ScanJob] = {}
        self._pending_heap: list[tuple[int, int, str]] = []
        self._active: dict[int, tuple[ScanJob, asyncio.Task[ScanResult]]] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._next_request_id = 0
        self._view_id: int | None = None
        self._closed = False

    async def start(self) -> None:
        """Start the fixed worker pool."""

        if self._workers:
            return
        self._workers = [
            asyncio.create_task(self._worker(), name=f"compsizer-scan-{index}")
            for index in range(self.concurrency)
        ]

    async def set_view(self, view_id: int, requests: Iterable[ScanRequest]) -> None:
        """Replace or update the jobs associated with the current browser view."""

        request_map: dict[str, ScanRequest] = {}
        for request in requests:
            key = path_key(request.path)
            existing = request_map.get(key)
            if existing is None or request.priority < existing.priority:
                request_map[key] = request

        async with self._condition:
            if self._closed or (self._view_id is not None and view_id < self._view_id):
                return
            view_changed = self._view_id != view_id
            self._view_id = view_id
            desired_keys = set(request_map)
            for job, task in tuple(self._active.values()):
                if (
                    view_changed
                    or job.view_id != view_id
                    or path_key(job.path) not in desired_keys
                ):
                    task.cancel()
            if view_changed:
                self._pending.clear()
                self._pending_heap.clear()
            else:
                for key in tuple(self._pending):
                    if key not in desired_keys:
                        del self._pending[key]
            active_paths = {
                path_key(job.path)
                for job, _task in self._active.values()
                if job.view_id == view_id
            }
            new_heap_entries: list[tuple[int, int, str]] = []
            for key, request in request_map.items():
                if key in active_paths:
                    continue
                existing = self._pending.get(key)
                if existing is not None and existing.priority == request.priority:
                    continue
                self._next_request_id += 1
                job = ScanJob(
                    request_id=self._next_request_id,
                    path=request.path,
                    view_id=view_id,
                    priority=request.priority,
                )
                self._pending[key] = job
                new_heap_entries.append((job.priority, job.request_id, key))
            if view_changed:
                self._pending_heap = new_heap_entries
                heapq.heapify(self._pending_heap)
            else:
                for entry in new_heap_entries:
                    heapq.heappush(self._pending_heap, entry)
            self._compact_pending_heap()
            self._condition.notify_all()

    async def close(self) -> None:
        """Cancel queued work, active scans, and worker tasks."""

        async with self._condition:
            if self._closed:
                return
            self._closed = True
            self._pending.clear()
            self._pending_heap.clear()
            for _job, task in self._active.values():
                task.cancel()
            self._condition.notify_all()
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        await self.runner.close()

    async def _worker(self) -> None:
        """Run jobs until the manager is closed."""

        while True:
            async with self._condition:
                while not self._pending and not self._closed:
                    await self._condition.wait()
                if self._closed:
                    return
                job = self._pop_pending()
                if job is None:
                    continue

            scan_task = asyncio.create_task(self.runner.scan(job.path))
            self._active[job.request_id] = (job, scan_task)
            try:
                await self._emit(job, ScanResult.running(job.path))
                result = await scan_task
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
                continue
            except Exception as exc:  # pragma: no cover - process boundary safeguard
                LOGGER.exception("Unexpected scan failure for %s", job.path)
                result = ScanResult.error_result(
                    job.path, f"Unexpected scan failure: {exc}"
                )
            finally:
                self._active.pop(job.request_id, None)
                if not scan_task.done():
                    scan_task.cancel()
                    await asyncio.gather(scan_task, return_exceptions=True)
            await self._emit(job, result)

    def _pop_pending(self) -> ScanJob | None:
        """Pop the next current job, ignoring stale heap entries."""

        while self._pending_heap:
            _priority, request_id, key = heapq.heappop(self._pending_heap)
            job = self._pending.get(key)
            if job is None or job.request_id != request_id:
                continue
            del self._pending[key]
            return job
        return None

    def _compact_pending_heap(self) -> None:
        """Rebuild the heap when stale entries exceed the live queue."""

        if len(self._pending_heap) <= max(64, 2 * len(self._pending)):
            return
        self._pending_heap = [
            (job.priority, job.request_id, key) for key, job in self._pending.items()
        ]
        heapq.heapify(self._pending_heap)

    async def _emit(self, job: ScanJob, result: ScanResult) -> None:
        """Send one update without allowing a UI callback to kill a worker."""

        try:
            await self.callback(job, result)
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - application boundary safeguard
            LOGGER.exception("Unable to publish scan update for %s", job.path)
