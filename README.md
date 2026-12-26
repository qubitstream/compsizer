# Compsizer

Browse folders and see their size statistics without waiting for full scans.
Compsizer is a keyboard-driven terminal browser for Linux Btrfs and Windows
NTFS. Entry names appear first; size results fill in as scans finish.

![Compsizer Btrfs demo with synthetic file and directory measurements](doc/compsizer.png)

## Why use it?

- **Keep browsing while it scans.** Compsizer measures folders in the
  background and shows results as they arrive. On Btrfs and NTFS, it then
  measures files on the current page.
- **See compression at a glance.** Size bars show disk usage and savings.
  Btrfs scans show compression data; NTFS scans compare logical size with
  allocated space and flag compressed or sparse files.
- **Jump straight to a folder.** Enter an absolute or relative path, or find a
  child folder by typing part of its name.
- **Scan NTFS safely.** Windows scans read file metadata, not file contents.
  They do not change compression settings, and hard-linked files count once.

## Requirements

- Python 3.11 or newer and [`uv`](https://docs.astral.sh/uv/).
- A terminal that supports interactive text apps. `uv` installs the app's
  Textual dependency automatically.
- **Linux:** Btrfs and `compsize` are needed for Btrfs compression data. If a
  scan needs more permission, Compsizer asks before running `compsize` with
  `sudo`; the app itself never runs as root. If you decline, GNU `du` from
  coreutils is needed for estimates.
- **Windows:** Windows 10 or newer. NTFS volumes provide compression data;
  other filesystems can be browsed without compression measurements. The
  standard Command Prompt (`cmd.exe`) is supported.

## Run it

Run Compsizer directly from GitHub. This needs `uv` and Git:

```console
uvx --from git+https://github.com/qubitstream/compsizer compsizer
```

To install the `compsizer` command permanently:

```console
uv tool install git+https://github.com/qubitstream/compsizer
```

Then start it in the current directory, or pass a starting folder:

```console
compsizer
compsizer "$HOME/Videos"
```

On Windows, use the same commands from `cmd.exe`:

```bat
compsizer "C:\Users\Ada\Videos"
```

To append diagnostic logs, including debug details, to a UTF-8 file:

```console
compsizer --log-file compsizer.log
```

Log files may include full filesystem paths.

## Use it

| Key                      | Action                                                             |
| ------------------------ | ------------------------------------------------------------------ |
| `Up` / `Down`, `j` / `k` | Select a folder or file                                            |
| `Enter` or `l`           | Open the selected folder                                           |
| `Backspace` or `h`       | Go to the parent folder                                            |
| `Home` / `End`           | Go to the first or last entry on the page                          |
| `PageUp` / `PageDown`    | Change entry pages                                                 |
| `Tab`                    | Switch panes; in the path prompt, complete the selected suggestion |
| `g`                      | Enter a path or search up to 100 child folders                     |
| `i`                      | Show details for the selected entry                                |
| `a`                      | Show About and license                                             |
| `s`                      | Change sorting: size, ratio, savings, or name                      |
| `r`                      | Refresh the current folder and its measurements                    |
| `c`                      | Turn the in-memory result cache on or off                          |
| `?` / `q`                | Show help / quit                                                   |

**Example:** press `g` and edit the path to `../Photos` or
`C:\Users\Ada\Photos`. To find a child folder, keep its parent path and type
part of the folder name. Use `Up` and `Down` to choose a match, then press
`Tab` to complete it. `Enter` opens the path in the input. Press `Esc` to
cancel. For a network share, add a backslash after the share name to suggest
its child folders, for example `\\server\share\`.

## Read the results

- The `T` column shows `D` for directories and `F` for files.
- On Btrfs, directory rows show recursive uncompressed extent sizes. File
  rows show logical sizes; per-file `compsize` statistics run in the background
  and appear in file details. A `~` marks a `du` estimate instead of an exact
  Btrfs measurement.
- On NTFS, file rows show logical size. Their bars and `Stored/Logical` ratios
  compare allocated space with logical size. File details show allocated size
  and compressed or sparse attributes.
- The flags are `C` for compressed data found, `S` for sparse NTFS files, and
  `?` when compression status is unknown. Press `i` for scan details.

## Limitations

- Compsizer lists direct child files and folders. Folder measurements cover
  their recursive subtrees.
- Exact compression data is available for Btrfs on Linux and NTFS on Windows.
  Other Windows filesystems remain browsable without compression measurements.
- `du` results are estimates, not Btrfs extent statistics. Btrfs folders can
  share extents, so their measurements may overlap and should not be added as a
  unique total.
- On Windows, directory links and junctions are browsable but skipped when
  measuring their parent folder.
- Results are cached only while Compsizer is running. Press `r` to refresh after
  files change.

## Development

From the project folder, run the app and the checks:

```console
uv run compsizer
uv run python -m unittest discover -s tests -v
uv run ruff check
uv run ruff format --check
uv run ty check src
```

Version 0.1.0 is the last version that is one standalone script.

## License

Copyright (C) 2026 Christoph Haunschmidt. Compsizer is licensed under the
[GNU General Public License v3.0 or later](LICENSE).
