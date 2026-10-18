# File sizes in the current directory

**Status:** Implemented (issue [#2](https://metatron.exojam.com/christoph/compsizer/issues/2))

## Goal

Show direct child files alongside the existing directory compression statistics
when browsing a directory. Keep navigation responsive and preserve the current
directory-scanning behavior.

## Agreed behavior

- Show files in the current directory only. Do not recursively list files from
  child directories.
- Prioritize the existing directory-size calculations. After they complete,
  collect per-file compression statistics in the background.
- Run `compsize` once per file on Btrfs. Its report for a single file provides
  that file's extent statistics.
- On NTFS, use the existing metadata API to measure each visible file's logical
  and allocated sizes and its compressed and sparse attributes. Show the
  stored/logical ratio and do not present these values as Btrfs extent data.
- Start with files on the current page. Queue files on later pages when the
  user opens those pages.
- Keep per-file work bounded, cancellable, and independent of navigation and
  directory results. Reuse the existing consent-based elevation flow when
  required.
- Show each file's logical size from metadata. On Btrfs, show its `compsize`
  extent statistics and a file bar with `Disk Usage` and savings. On NTFS, show
  the stored/logical ratio and use allocated and logical sizes for the file bar.
  Use the largest measured item in the current directory as the shared scale
  for directory and file bars. The scale can grow as file scans complete.
  Label the `Disk Usage`, `Uncompressed`, and
  `Referenced` values clearly; do not present them as generic allocated and
  logical sizes. If the interface cannot fit all values, show logical size in
  the list and provide extent statistics in file details.
- Keep files and directories in one list, with directories grouped first. Add a
  `T` column that shows `D` for directories and `F` for files.
  Sort by name or size within each group, and preserve selection when results
  update the list. Size sorting uses recursive uncompressed extent bytes for
  Btrfs directories and logical size for files.
- Apply the existing page limit to the combined list and show the total entry
  count.
- Collect metadata off the UI thread. A failed or unavailable size must be
  shown as unknown, not zero; one failed file must not hide other entries.
- Do not follow symlinks for size collection by default.
- Preserve directory navigation behavior. Enter on a file does not navigate
  or start a directory scan.
- Keep directory compression statistics distinct from per-file measurements.
  Show pending, unavailable, or failed file measurements with a compact status
  indicator.
- Refresh invalidates file measurements. Ignore delayed results after leaving
  the directory or when the file identity has changed.

## Implementation note

A `compsize` report for one file provides aggregate extent statistics for that
file. The per-file scan can therefore use one `compsize` invocation per file,
after the current directory's directory scans complete. Start with the current
page and queue later pages on demand. Use bounded background work so this does
not delay directory results or navigation.
