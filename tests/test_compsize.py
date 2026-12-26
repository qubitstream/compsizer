import asyncio
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fakes import FakeRunner

from compsizer.compsize import (
    CompsizeParseError,
    CompsizeRunner,
    DuRunner,
    parse_compsize_output,
)
from compsizer.models import (
    CompressionStatus,
    CompressionTypeStats,
    DirectoryEntry,
    DirectoryRecord,
    ScanMethod,
    ScanResult,
    ScanState,
)
from compsizer.rendering import BarScales
from compsizer.widgets import FLAGS_COLUMN_WIDTH, DirectoryRow


class ParserTests(unittest.TestCase):
    """Test the standalone compsize report parser."""

    def test_parses_total_and_multiple_compression_types(self) -> None:
        stdout = """
        Processed 3 files.
        Type       Perc   Disk Usage   Uncompressed   Referenced
        TOTAL      41%    400          1000           1200
        none       100%   100           100            100
        zstd       0%     0            0              0
        zstd       20%    300          900            1100
        """

        report = parse_compsize_output(stdout)

        self.assertEqual(report.disk_usage_bytes, 400)
        self.assertEqual(report.uncompressed_bytes, 1000)
        self.assertEqual(report.referenced_bytes, 1200)
        self.assertEqual(report.compression_types, ("none", "zstd"))
        self.assertEqual(
            report.compression_type_stats,
            (
                CompressionTypeStats("none", 100, 100),
                CompressionTypeStats("zstd", 300, 900),
            ),
        )
        self.assertEqual(report.files_scanned, 3)
        self.assertIs(report.compression_status, CompressionStatus.PRESENT)
        self.assertIs(report.status_for_scan(complete=False), CompressionStatus.PRESENT)
        result = ScanResult(
            Path("/tmp/example"),
            ScanState.COMPLETE,
            report.disk_usage_bytes,
            report.uncompressed_bytes,
            report.referenced_bytes,
        )
        self.assertAlmostEqual(result.ratio or 0.0, 0.4)

    def test_parses_compression_types_before_a_trailing_total(self) -> None:
        report = parse_compsize_output(
            "Processed 2 files, 3 extents.\n"
            "Type       Perc   Disk Usage   Uncompressed   Referenced\n"
            "none       100%   100          100            100\n"
            "zstd       20%    300          900            1100\n"
            "TOTAL      41%    400          1000           1200\n"
        )

        self.assertEqual(report.compression_types, ("none", "zstd"))
        self.assertEqual(report.disk_usage_bytes, 400)
        self.assertIs(report.compression_status, CompressionStatus.PRESENT)
        self.assertEqual(report.files_scanned, 2)

    def test_compression_status_distinguishes_absent_unknown_and_partial(self) -> None:
        uncompressed = parse_compsize_output(
            "none 100% 100 100 100\nTOTAL 100% 100 100 100\n"
        )
        unknown_type = parse_compsize_output(
            "future-codec 50% 50 100 100\nTOTAL 50% 50 100 100\n"
        )
        incomplete = parse_compsize_output(
            "none 100% 100 100 100\nTOTAL 100% 100 100 100\n",
            "warning: some extents were skipped\n",
        )

        self.assertIs(uncompressed.compression_status, CompressionStatus.ABSENT)
        self.assertIs(unknown_type.compression_status, CompressionStatus.UNKNOWN)
        self.assertIs(incomplete.compression_status, CompressionStatus.UNKNOWN)
        self.assertIs(
            incomplete.status_for_scan(complete=False), CompressionStatus.UNKNOWN
        )
        self.assertIs(
            uncompressed.status_for_scan(complete=False), CompressionStatus.UNKNOWN
        )
        self.assertIs(
            uncompressed.status_for_scan(complete=True), CompressionStatus.ABSENT
        )

    def test_uses_only_the_last_processed_report(self) -> None:
        report = parse_compsize_output(
            "Processed 1 files.\n"
            "zstd       20%    5            10             10\n"
            "TOTAL      100%   10           10             10\n"
            "Processed 2 files, 3 extents.\n"
            "none       100%   10           10             10\n"
            "TOTAL      100%   10           10             10\n"
        )

        self.assertEqual(report.compression_types, ("none",))
        self.assertEqual(report.disk_usage_bytes, 10)
        self.assertIs(report.compression_status, CompressionStatus.ABSENT)
        self.assertEqual(report.files_scanned, 2)

    def test_uses_stderr_as_a_warning(self) -> None:
        report = parse_compsize_output(
            "TOTAL 50% 50 100 100\n",
            "warning: one extent was skipped\n",
        )

        self.assertEqual(report.warning, "warning: one extent was skipped")

    def test_parses_empty_results(self) -> None:
        empty_from_stderr = parse_compsize_output("", "No files.\n")
        empty_from_stdout = parse_compsize_output("No files.\n")
        empty_processed = parse_compsize_output("Processed 0 files.\n")
        empty_processed_details = parse_compsize_output(
            "Processed 0 files, 0 extents.\n"
        )
        empty_processed_stderr = parse_compsize_output(
            "", "Processed 0 files, 0 extents.\n"
        )

        for report in (
            empty_from_stderr,
            empty_from_stdout,
            empty_processed,
            empty_processed_details,
            empty_processed_stderr,
        ):
            self.assertTrue(report.empty)
            self.assertEqual(report.disk_usage_bytes, 0)
            self.assertEqual(report.uncompressed_bytes, 0)
            self.assertIs(report.compression_status, CompressionStatus.ABSENT)
            self.assertEqual(report.files_scanned, 0)

    def test_ignores_unexpected_spacing(self) -> None:
        report = parse_compsize_output("\tTOTAL\t99%\t10\t20\t30\n")

        self.assertEqual(
            (
                report.disk_usage_bytes,
                report.uncompressed_bytes,
                report.referenced_bytes,
            ),
            (10, 20, 30),
        )

    def test_rejects_malformed_output(self) -> None:
        with self.assertRaises(CompsizeParseError):
            parse_compsize_output("TOTAL 50% not-a-byte 10 10\n")
        with self.assertRaises(CompsizeParseError):
            parse_compsize_output("Processed 4 files.\n")


@unittest.skipUnless(os.name == "posix", "Exercises POSIX command-line runners")
class RunnerTests(unittest.IsolatedAsyncioTestCase):
    """Test subprocess, fallback, and elevation behavior without Btrfs."""

    @staticmethod
    def _write_executable(path: Path, content: str) -> None:
        """Create a temporary executable for subprocess tests."""

        path.write_text(f"#!/bin/sh\n{content}", encoding="utf-8")
        path.chmod(0o755)

    def test_compsize_runner_constructs_without_effective_uid_api(self) -> None:
        with patch.object(os, "geteuid", None, create=True):
            runner = CompsizeRunner()

        self.assertFalse(runner._running_as_root)

    def test_trusted_executable_lookup_splits_platform_path_separator(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            trusted = root / "trusted"
            trusted.mkdir()
            executable = trusted / "compsize"
            self._write_executable(executable, "exit 0\n")
            other = root / "other"
            other.mkdir()

            with (
                patch("compsizer.compsize.os.pathsep", ";"),
                patch(
                    "compsizer.compsize.SYSTEM_EXECUTABLE_PATH",
                    f"{trusted};{other}",
                ),
            ):
                resolved = CompsizeRunner._trusted_executable_path("compsize")

            self.assertEqual(resolved, os.fspath(executable.resolve()))

    def test_trusted_executable_lookup_rejects_external_paths_and_symlinks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            trusted = root / "trusted"
            trusted.mkdir()
            external = root / "external"
            self._write_executable(external, "exit 0\n")
            (trusted / "compsize").symlink_to(external)

            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(trusted)):
                self.assertIsNone(CompsizeRunner._trusted_executable_path("compsize"))
                self.assertIsNone(
                    CompsizeRunner._trusted_executable_path(os.fspath(external))
                )

    async def test_sudo_startup_failures_do_not_request_authorization_again(
        self,
    ) -> None:
        for startup_error in (
            FileNotFoundError("not found"),
            PermissionError("permission denied"),
        ):
            with (
                self.subTest(error=type(startup_error).__name__),
                tempfile.TemporaryDirectory() as temporary_directory,
            ):
                root = Path(temporary_directory)
                sudo = root / "sudo"
                compsize = root / "compsize"
                self._write_executable(sudo, "exit 0\n")
                self._write_executable(compsize, "exit 0\n")
                authorization_calls = 0

                async def authorize(_command: list[str]) -> bool:
                    nonlocal authorization_calls
                    authorization_calls += 1
                    return False

                runner = CompsizeRunner(
                    "compsize",
                    sudo_executable="sudo",
                    authorization_callback=authorize,
                    fallback_runner=FakeRunner(),
                )
                runner._running_as_root = False
                runner._sudo_enabled = True
                with (
                    patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)),
                    patch(
                        "asyncio.create_subprocess_exec",
                        side_effect=startup_error,
                    ) as spawn,
                ):
                    result = await runner.scan(root / "target")

                self.assertIs(result.state, ScanState.ERROR)
                self.assertIn(os.fspath(sudo), result.error or "")
                self.assertEqual(authorization_calls, 0)
                self.assertIs(
                    spawn.await_args.kwargs["stdin"],
                    asyncio.subprocess.DEVNULL,
                )
                await runner.close()

    async def test_missing_executable_becomes_row_error(self) -> None:
        runner = CompsizeRunner("compsize-command-that-does-not-exist")

        result = await runner.scan(Path("/tmp/example"))

        self.assertIs(result.state, ScanState.ERROR)
        self.assertIn("not found", result.error or "")
        self.assertIs(result.scan_method, ScanMethod.COMPSIZE)
        await runner.close()

    async def test_du_runner_returns_allocated_and_apparent_size_estimates(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            du = root / "du"
            self._write_executable(
                du,
                'case " $* " in\n'
                '  *" --apparent-size "*) printf "1200\\tignored\\n" ;;\n'
                '  *) printf "700\\tignored\\n" ;;\n'
                "esac\n",
            )
            path = root / "directory with spaces"
            runner = DuRunner(str(du))

            result = await runner.scan(path)

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.disk_usage_bytes, 700)
            self.assertEqual(result.uncompressed_bytes, 1200)
            self.assertTrue(result.is_estimate)
            self.assertIs(result.scan_method, ScanMethod.DU)
            self.assertIsNone(result.ratio)
            self.assertIsNone(result.ratio_fraction)
            record = DirectoryRecord(DirectoryEntry(path, path.name), result, 0)
            row = DirectoryRow(record, BarScales.from_records([record]))
            self.assertIn("~700 B", row.render().plain)
            self.assertIn("~1.2 KiB", row.render().plain)
            await runner.close()

    async def test_du_runner_keeps_partial_totals_with_a_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            du = root / "du"
            self._write_executable(
                du,
                'case " $* " in\n'
                '  *" --apparent-size "*) printf "1200\\tignored\\n" ;;\n'
                '  *) printf "700\\tignored\\n"; '
                "printf 'du: permission denied\\n' >&2; exit 1 ;;\n"
                "esac\n",
            )
            runner = DuRunner(str(du))

            result = await runner.scan(root / "partial")

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.disk_usage_bytes, 700)
            self.assertEqual(result.uncompressed_bytes, 1200)
            self.assertIn("permission denied", result.warning or "")
            await runner.close()

    async def test_missing_du_returns_a_row_error(self) -> None:
        runner = DuRunner("du-command-that-does-not-exist")

        result = await runner.scan(Path("/tmp/example"))

        self.assertIs(result.state, ScanState.ERROR)
        self.assertIn("not found", result.error or "")
        self.assertIs(result.scan_method, ScanMethod.DU)
        await runner.close()

    async def test_permission_failure_uses_passwordless_sudo_after_consent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            compsize = root / "compsize"
            sudo = root / "sudo"
            self._write_executable(
                compsize,
                'if [ "${COMPSIZER_TEST_ELEVATED:-}" != 1 ]; then\n'
                "  printf '%s: SEARCH_V2: Operation not permitted\\n' \"$4\" >&2\n"
                "  exit 1\n"
                "fi\n"
                "printf 'Processed 4 files.\\nzstd 50%% 50 100 100\\n"
                "TOTAL 50%% 50 100 100\\n'\n",
            )
            self._write_executable(
                sudo,
                '[ "$1" = -n ] || exit 88\n'
                "shift\n"
                '[ "$1" = -- ] || exit 88\n'
                "shift\n"
                'COMPSIZER_TEST_ELEVATED=1 exec "$@"\n',
            )
            authorization_calls = 0

            async def authorize(_command: list[str]) -> bool:
                nonlocal authorization_calls
                authorization_calls += 1
                return True

            runner = CompsizeRunner(
                str(compsize),
                sudo_executable=str(sudo),
                authorization_callback=authorize,
            )

            with (
                patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)),
                patch(
                    "compsizer.filesystem.FilesystemDetector.filesystem_type_for_path",
                    return_value="btrfs",
                ),
            ):
                result = await runner.scan(root / "first")

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.filesystem_type, "btrfs")
            self.assertIs(result.scan_method, ScanMethod.COMPSIZE)
            self.assertIs(result.compression_status, CompressionStatus.PRESENT)
            self.assertEqual(result.files_scanned, 4)
            self.assertEqual(
                result.compression_type_stats,
                (CompressionTypeStats("zstd", 50, 100),),
            )
            record = DirectoryRecord(
                DirectoryEntry(result.path, result.path.name), result, 0
            )
            row = DirectoryRow(record, BarScales.from_records([record]))
            self.assertEqual(row.render().plain[-FLAGS_COLUMN_WIDTH:].strip(), "C")
            self.assertEqual(authorization_calls, 1)
            await runner.close()

    async def test_permission_failure_prompts_once_for_concurrent_scans(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            compsize = root / "compsize"
            sudo = root / "sudo"
            marker = root / "authorized"
            self._write_executable(
                compsize,
                'if [ "${COMPSIZER_TEST_ELEVATED:-}" != 1 ]; then\n'
                "  printf '%s: SEARCH_V2: Operation not permitted\\n' \"$4\" >&2\n"
                "  exit 1\n"
                "fi\n"
                "printf 'TOTAL 50%% 50 100 100\\n'\n",
            )
            self._write_executable(
                sudo,
                f'[ "$1" = -n ] || exit 88\n'
                "shift\n"
                '[ "$1" = -- ] || exit 88\n'
                "shift\n"
                f"[ -f {shlex.quote(os.fspath(marker))} ] || "
                "{ printf 'sudo: a password is required\\n' >&2; exit 1; }\n"
                'COMPSIZER_TEST_ELEVATED=1 exec "$@"\n',
            )
            authorization_calls = 0

            async def authorize(command: list[str]) -> bool:
                nonlocal authorization_calls
                authorization_calls += 1
                self.assertEqual(command[-1], "--help")
                await asyncio.sleep(0.01)
                marker.touch()
                return True

            runner = CompsizeRunner(
                str(compsize),
                sudo_executable=str(sudo),
                authorization_callback=authorize,
            )

            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)):
                results = await asyncio.gather(
                    runner.scan(root / "first"),
                    runner.scan(root / "second"),
                )

            self.assertEqual(
                [result.state for result in results],
                [ScanState.COMPLETE, ScanState.COMPLETE],
            )
            self.assertEqual(authorization_calls, 1)
            await runner.close()

    async def test_permission_warning_makes_partial_report_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            compsize = root / "compsize"
            sudo = root / "sudo"
            self._write_executable(
                compsize,
                'if [ "${COMPSIZER_TEST_ELEVATED:-}" != 1 ]; then\n'
                "  printf 'TOTAL 50%% 50 100 100\\n'\n"
                "  printf '%s: Permission denied\\n' \"$4\" >&2\n"
                "  exit 0\n"
                "fi\n"
                "printf 'TOTAL 25%% 25 100 100\\n'\n",
            )
            self._write_executable(
                sudo,
                '[ "$1" = -n ] || exit 88\n'
                "shift\n"
                '[ "$1" = -- ] || exit 88\n'
                "shift\n"
                'COMPSIZER_TEST_ELEVATED=1 exec "$@"\n',
            )
            authorization_calls = 0

            async def authorize(_command: list[str]) -> bool:
                nonlocal authorization_calls
                authorization_calls += 1
                return True

            runner = CompsizeRunner(
                str(compsize),
                sudo_executable=str(sudo),
                authorization_callback=authorize,
            )

            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)):
                result = await runner.scan(root / "partial")

            self.assertIs(result.state, ScanState.COMPLETE)
            self.assertEqual(result.disk_usage_bytes, 25)
            self.assertEqual(authorization_calls, 1)
            await runner.close()

    async def test_non_btrfs_failure_does_not_request_elevation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            compsize = root / "compsize"
            self._write_executable(
                compsize,
                "printf '%s: Not btrfs (or SEARCH_V2 unsupported).\\n' \"$4\" >&2\n"
                "exit 1\n",
            )
            authorization_calls = 0

            async def authorize(_command: list[str]) -> bool:
                nonlocal authorization_calls
                authorization_calls += 1
                return True

            runner = CompsizeRunner(
                str(compsize),
                authorization_callback=authorize,
            )

            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)):
                result = await runner.scan(root / "not-btrfs")

            self.assertIs(result.state, ScanState.ERROR)
            self.assertIn("Not btrfs", result.error or "")
            self.assertEqual(authorization_calls, 0)
            await runner.close()

    async def test_declining_elevation_uses_du_without_repeated_prompts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            compsize = root / "compsize"
            sudo = root / "sudo"
            du = root / "du"
            compsize_calls = root / "compsize-calls"
            self._write_executable(
                compsize,
                f"printf x >> {shlex.quote(os.fspath(compsize_calls))}\n"
                "printf '%s: SEARCH_V2: Operation not permitted\\n' \"$4\" >&2\n"
                "exit 1\n",
            )
            self._write_executable(
                sudo,
                "printf 'sudo: a password is required\\n' >&2\nexit 1\n",
            )
            self._write_executable(
                du,
                'case " $* " in\n'
                '  *" --apparent-size "*) printf "1200\\tignored\\n" ;;\n'
                '  *) printf "700\\tignored\\n" ;;\n'
                "esac\n",
            )
            authorization_calls = 0

            async def decline(_command: list[str]) -> bool:
                nonlocal authorization_calls
                authorization_calls += 1
                return False

            runner = CompsizeRunner(
                str(compsize),
                sudo_executable=str(sudo),
                authorization_callback=decline,
                fallback_runner=DuRunner(str(du)),
            )

            with (
                patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)),
                patch(
                    "compsizer.filesystem.FilesystemDetector.filesystem_type_for_path",
                    return_value="btrfs",
                ),
            ):
                first = await runner.scan(root / "first")
                second = await runner.scan(root / "second")

            self.assertIs(first.state, ScanState.COMPLETE)
            self.assertIs(second.state, ScanState.COMPLETE)
            self.assertEqual(first.disk_usage_bytes, 700)
            self.assertEqual(first.uncompressed_bytes, 1200)
            self.assertEqual(first.filesystem_type, "btrfs")
            self.assertIs(first.scan_method, ScanMethod.DU)
            self.assertIn("declined", first.warning or "")
            self.assertIn("du estimates", second.warning or "")
            self.assertEqual(authorization_calls, 1)
            self.assertEqual(compsize_calls.read_text(encoding="utf-8"), "x")

            runner.reset_privilege_decision()
            with patch("compsizer.compsize.SYSTEM_EXECUTABLE_PATH", os.fspath(root)):
                await runner.scan(root / "third")
            self.assertEqual(authorization_calls, 2)
            self.assertEqual(compsize_calls.read_text(encoding="utf-8"), "xx")
            await runner.close()
