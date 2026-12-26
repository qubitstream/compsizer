"""Fake scan runners and Windows APIs for tests."""

import asyncio
import threading
from pathlib import Path

from compsizer.compsize import CompsizeRunner
from compsizer.models import ScanMethod, ScanResult, ScanState
from compsizer.windows import WindowsFileMetadata


class FakeRunner:
    """Small asynchronous runner used to test bounded scheduling."""

    def __init__(
        self,
        delay: float = 0.01,
        uncompressed_by_name: dict[str, int] | None = None,
    ) -> None:
        self.delay = delay
        self.uncompressed_by_name = uncompressed_by_name or {}
        self.active = 0
        self.maximum_active = 0
        self.closed = False

    async def scan(self, path: Path) -> ScanResult:
        """Return a predictable result after a short asynchronous delay."""

        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            uncompressed = self.uncompressed_by_name.get(
                path.name, 200 if path.name == "beta" else 100
            )
            return ScanResult(path, ScanState.COMPLETE, 10, uncompressed, uncompressed)
        finally:
            self.active -= 1

    async def close(self) -> None:
        """Record manager shutdown."""

        self.closed = True


class ErrorRunner:
    """Count scans that always end in a visible error."""

    def __init__(self) -> None:
        self.calls: list[Path] = []

    async def scan(self, path: Path) -> ScanResult:
        """Return one deterministic scan error."""

        self.calls.append(path)
        await asyncio.sleep(0.01)
        return ScanResult.error_result(path, "test scan failure")

    async def close(self) -> None:
        """Stop the fake runner."""


class FakeCompsizeRunner(CompsizeRunner):
    """Return Btrfs measurements and hold directory scans until released."""

    def __init__(self) -> None:
        super().__init__()
        self.release_directories = asyncio.Event()
        self.file_calls: list[Path] = []
        self.active_files = 0
        self.maximum_active_files = 0

    async def scan(self, path: Path) -> ScanResult:
        """Measure one path without starting an external process."""

        if path.is_dir():
            await self.release_directories.wait()
        else:
            self.file_calls.append(path)
            self.active_files += 1
            self.maximum_active_files = max(
                self.maximum_active_files, self.active_files
            )
            try:
                await asyncio.sleep(0.001)
            finally:
                self.active_files -= 1
        return ScanResult(
            path,
            ScanState.COMPLETE,
            50,
            100,
            100,
            scan_method=ScanMethod.COMPSIZE,
        )


class FakeWindowsFileApi:
    """Provide deterministic volume and metadata results for Windows scans."""

    def __init__(
        self,
        filesystem: str,
        metadata_by_name: dict[str, WindowsFileMetadata],
        inaccessible_names: set[str] | None = None,
    ) -> None:
        self.filesystem = filesystem
        self.metadata_by_name = metadata_by_name
        self.inaccessible_names = inaccessible_names or set()
        self.inspected_names: list[str] = []
        self.filesystem_paths: list[Path] = []

    def filesystem_type(self, path: Path) -> str:
        """Return the configured filesystem name."""

        self.filesystem_paths.append(path)
        return self.filesystem

    def inspect_path(self, path: Path) -> WindowsFileMetadata:
        """Return configured metadata or emulate an access denial."""

        if not path.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        if path.name not in self.metadata_by_name and path.is_dir():
            return WindowsFileMetadata(
                file_identity=None,
                logical_size=0,
                allocated_size=0,
                is_directory=True,
                is_reparse_point=False,
                is_compressed=False,
                is_sparse=False,
            )
        self.inspected_names.append(path.name)
        if path.name in self.inaccessible_names:
            raise PermissionError(f"Access denied: {path.name}")
        return self.metadata_by_name[path.name]


class BlockingWindowsFileApi(FakeWindowsFileApi):
    """Hold metadata calls so cancellation and worker limits can be checked."""

    def __init__(self) -> None:
        super().__init__(
            "NTFS",
            {
                "payload.bin": WindowsFileMetadata(
                    file_identity=(3, b"payload-id"),
                    logical_size=10,
                    allocated_size=8,
                    is_directory=False,
                    is_reparse_point=False,
                    is_compressed=False,
                    is_sparse=False,
                )
            },
        )
        self.started = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        self.inspect_count = 0

    def inspect_path(self, path: Path) -> WindowsFileMetadata:
        """Wait for the test to release one file metadata request."""

        if path.is_dir():
            return WindowsFileMetadata(
                file_identity=None,
                logical_size=0,
                allocated_size=0,
                is_directory=True,
                is_reparse_point=False,
                is_compressed=False,
                is_sparse=False,
            )
        with self._lock:
            self.inspect_count += 1
        self.started.set()
        self.release.wait(timeout=2)
        return self.metadata_by_name[path.name]
