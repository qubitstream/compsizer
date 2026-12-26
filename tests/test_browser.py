import asyncio
import unittest
from pathlib import Path

from fakes import FakeRunner

from compsizer.browser import BrowserModel, ResultCache, ScanManager, sort_records
from compsizer.models import (
    DirectoryEntry,
    DirectoryListing,
    DirectoryRecord,
    EntryKind,
    ScanJob,
    ScanRequest,
    ScanResult,
    ScanState,
    SortMode,
)
from compsizer.rendering import BarScales, render_bar


class CacheTests(unittest.TestCase):
    """Test process-local cache behavior."""

    def test_insert_retrieve_bypass_and_invalidate(self) -> None:
        path = Path("/tmp/cache-entry")
        result = ScanResult(path, ScanState.COMPLETE, 5, 10, 10)
        cache = ResultCache()

        cache.put(result)
        self.assertEqual(cache.get(path), result)
        cache.set_enabled(False)
        self.assertIsNone(cache.get(path))
        cache.put(ScanResult(path, ScanState.COMPLETE, 7, 14, 14))
        cache.set_enabled(True)
        self.assertEqual(cache.get(path), result)
        cache.invalidate([path])
        self.assertIsNone(cache.get(path))

    def test_errors_are_not_cached(self) -> None:
        cache = ResultCache()
        path = Path("/tmp/error-entry")

        cache.put(ScanResult.error_result(path, "failed"))

        self.assertEqual(len(cache), 0)


class SortingTests(unittest.TestCase):
    """Test stable identity-aware row ordering."""

    @staticmethod
    def record(
        name: str,
        ordinal: int,
        result: ScanResult,
    ) -> DirectoryRecord:
        """Build a record for a sorting assertion."""

        return DirectoryRecord(
            DirectoryEntry(Path("/root") / name, name), result, ordinal
        )

    def test_size_descending_puts_unknown_rows_after_known_rows(self) -> None:
        records = [
            self.record(
                "small",
                0,
                ScanResult(Path("/root/small"), ScanState.COMPLETE, 5, 10, 10),
            ),
            self.record(
                "large",
                1,
                ScanResult(Path("/root/large"), ScanState.COMPLETE, 5, 100, 100),
            ),
            self.record("pending", 2, ScanResult.pending(Path("/root/pending"))),
            self.record(
                "error", 3, ScanResult.error_result(Path("/root/error"), "failed")
            ),
        ]

        ordered = sort_records(records, SortMode.SIZE)

        self.assertEqual(
            [record.entry.name for record in ordered],
            ["large", "small", "pending", "error"],
        )

    def test_size_sort_keeps_exact_and_estimated_values_in_separate_groups(
        self,
    ) -> None:
        records = [
            self.record(
                "estimate-large",
                0,
                ScanResult(
                    Path("/root/estimate-large"),
                    ScanState.COMPLETE,
                    400,
                    2000,
                    None,
                    is_estimate=True,
                ),
            ),
            self.record(
                "exact-small",
                1,
                ScanResult(Path("/root/exact-small"), ScanState.COMPLETE, 10, 100, 100),
            ),
            self.record(
                "estimate-small",
                2,
                ScanResult(
                    Path("/root/estimate-small"),
                    ScanState.COMPLETE,
                    40,
                    50,
                    None,
                    is_estimate=True,
                ),
            ),
            self.record(
                "exact-large",
                3,
                ScanResult(Path("/root/exact-large"), ScanState.COMPLETE, 20, 200, 200),
            ),
        ]

        ordered = sort_records(records, SortMode.SIZE)

        self.assertEqual(
            [record.entry.name for record in ordered],
            ["exact-large", "exact-small", "estimate-large", "estimate-small"],
        )

    def test_bar_scales_are_independent_for_exact_and_estimated_results(
        self,
    ) -> None:
        exact = ScanResult(Path("/root/exact"), ScanState.COMPLETE, 40, 100, 100)
        estimate = ScanResult(
            Path("/root/estimate"),
            ScanState.COMPLETE,
            400,
            1000,
            None,
            is_estimate=True,
        )
        scales = BarScales.from_records(
            [
                DirectoryRecord(DirectoryEntry(exact.path, "exact"), exact, 0),
                DirectoryRecord(DirectoryEntry(estimate.path, "estimate"), estimate, 1),
            ]
        )

        exact_bar = render_bar(exact, scales.maximum_for(exact), 12)
        estimate_bar = render_bar(estimate, scales.maximum_for(estimate), 12)

        self.assertEqual(exact_bar.plain, estimate_bar.plain)

    def test_ratio_best_first(self) -> None:
        records = [
            self.record(
                "poor",
                0,
                ScanResult(Path("/root/poor"), ScanState.COMPLETE, 80, 100, 100),
            ),
            self.record(
                "best",
                1,
                ScanResult(Path("/root/best"), ScanState.COMPLETE, 20, 100, 100),
            ),
            self.record("pending", 2, ScanResult.pending(Path("/root/pending"))),
        ]

        ordered = sort_records(records, SortMode.RATIO)

        self.assertEqual(
            [record.entry.name for record in ordered], ["best", "poor", "pending"]
        )

    def test_savings_uses_absolute_byte_difference(self) -> None:
        records = [
            self.record(
                "large-modest",
                0,
                ScanResult(
                    Path("/root/large-modest"), ScanState.COMPLETE, 700, 1000, 1000
                ),
            ),
            self.record(
                "small-good",
                1,
                ScanResult(Path("/root/small-good"), ScanState.COMPLETE, 50, 400, 400),
            ),
            self.record(
                "waste",
                2,
                ScanResult(Path("/root/waste"), ScanState.COMPLETE, 120, 100, 100),
            ),
            self.record("pending", 3, ScanResult.pending(Path("/root/pending"))),
        ]

        ordered = sort_records(records, SortMode.SAVINGS)

        self.assertEqual(
            [record.entry.name for record in ordered],
            ["small-good", "large-modest", "waste", "pending"],
        )

    def test_name_sort_orders_all_rows_case_insensitively(self) -> None:
        records = [
            self.record("zeta", 0, ScanResult.pending(Path("/root/zeta"))),
            self.record(
                "Alpha", 1, ScanResult.error_result(Path("/root/Alpha"), "failed")
            ),
            self.record(
                "beta", 2, ScanResult(Path("/root/beta"), ScanState.COMPLETE, 5, 10, 10)
            ),
        ]

        ordered = sort_records(records, SortMode.NAME)

        self.assertEqual(
            [record.entry.name for record in ordered], ["Alpha", "beta", "zeta"]
        )

    def test_sort_mode_cycles_through_all_criteria(self) -> None:
        mode = SortMode.SIZE

        mode = mode.toggled()
        self.assertIs(mode, SortMode.RATIO)
        mode = mode.toggled()
        self.assertIs(mode, SortMode.SAVINGS)
        mode = mode.toggled()
        self.assertIs(mode, SortMode.NAME)
        self.assertIs(mode.toggled(), SortMode.SIZE)

    def test_file_entries_sort_by_logical_size_and_skip_directory_scans(self) -> None:
        root = Path("/root")
        directory = DirectoryEntry(root / "folder", "folder")
        smaller = DirectoryEntry(
            root / "small", "small", EntryKind.FILE, logical_size=10
        )
        larger = DirectoryEntry(
            root / "large", "large", EntryKind.FILE, logical_size=100
        )
        model = BrowserModel(root, ResultCache())
        view_id = model.begin_view(root)
        model.set_listing(view_id, DirectoryListing(root, (smaller, directory, larger)))

        ordered = model.sorted_records()
        requests = model.requests_for_missing_results()

        self.assertEqual(
            [record.entry.name for record in ordered], ["folder", "large", "small"]
        )
        self.assertEqual([request.path for request in requests], [directory.path])

    def test_visible_scan_requests_precede_offscreen_rows(self) -> None:
        root = Path("/root")
        entries = tuple(
            DirectoryEntry(root / name, name)
            for name in ("alpha", "beta", "gamma", "delta")
        )
        model = BrowserModel(root, ResultCache())
        view_id = model.begin_view(root)
        model.set_listing(view_id, DirectoryListing(root, entries))
        model.select(root / "beta")

        requests = model.requests_for_missing_results([root / "delta"])

        self.assertEqual(
            [
                request.path.name
                for request in sorted(requests, key=lambda item: item.priority)
            ],
            ["beta", "delta", "alpha", "gamma"],
        )
        self.assertEqual(
            {request.path for request in requests},
            {root / entry.name for entry in entries},
        )


class ScanManagerTests(unittest.IsolatedAsyncioTestCase):
    """Test bounded asynchronous scan scheduling."""

    async def test_limits_concurrent_scans(self) -> None:
        runner = FakeRunner()
        completed: list[Path] = []

        async def callback(_job: ScanJob, result: ScanResult) -> None:
            if result.state is ScanState.COMPLETE:
                completed.append(result.path)

        manager = ScanManager(runner, callback, concurrency=2)
        await manager.start()
        requests = [ScanRequest(Path(f"/root/{index}"), 1, index) for index in range(5)]
        await manager.set_view(1, requests)
        await asyncio.sleep(0.1)
        await manager.close()

        self.assertLessEqual(runner.maximum_active, 2)
        self.assertEqual(len(completed), 5)
        self.assertTrue(runner.closed)

    async def test_priority_updates_ignore_stale_heap_entries(self) -> None:
        runner = FakeRunner()
        completed: list[Path] = []
        all_done = asyncio.Event()

        async def callback(_job: ScanJob, result: ScanResult) -> None:
            if result.state is ScanState.COMPLETE:
                completed.append(result.path)
                if len(completed) == 2:
                    all_done.set()

        manager = ScanManager(runner, callback, concurrency=1)
        first = Path("/root/first")
        second = Path("/root/second")
        await manager.set_view(
            1,
            [ScanRequest(first, 1, 1), ScanRequest(second, 1, 0)],
        )
        await manager.set_view(
            1,
            [ScanRequest(first, 1, -1), ScanRequest(second, 1, 0)],
        )
        await manager.start()
        await asyncio.wait_for(all_done.wait(), timeout=1.0)
        await manager.close()

        self.assertEqual(completed, [first, second])
