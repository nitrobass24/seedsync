---
title: Usage
---

## Recommended Setup

The best way to use SeedSync is with **hard links** and a dedicated completion directory. This ensures each file is downloaded exactly once and is never re-downloaded — even after a container restart.

### How it works

1. **Configure your torrent client** (qBittorrent, ruTorrent, etc.) to hard link completed downloads into a dedicated directory. For example, if your client downloads to `/downloads/tv`, have it hard link completed files to `/downloads/complete`.
2. **Point SeedSync** at the completion directory (`/downloads/complete`).
3. **Enable Auto-Queue** and turn on **"Delete from remote after download"** in Settings.

Hard links don't consume extra disk space on the seedbox — they create another reference to the same data on disk. When SeedSync finishes syncing and deletes from `/downloads/complete`, only the hard link is removed. The original file stays intact for seeding.

:::note
Hard links only work when both directories are on the **same filesystem**. If your download and completion directories are on different mounts, use a bind mount to place them on the same filesystem, or use a copy-on-complete script instead (at the cost of extra disk space).
:::

### Setting up hard links

- **qBittorrent**: Use [qbit-hardlinker](https://github.com/gravelfreeman/qbit-hardlinker) to automatically hard link completed downloads to your SeedSync directory.
- **ruTorrent**: Use a post-completion script that creates hard links. Note that the Autotools "Move to" option performs a *move*, not a hard link — this would break seeding since the original file is relocated.

### Example directory layout

```text
/downloads/
├── tv/              ← Sonarr downloads here, torrents continue seeding
├── movies/          ← Radarr downloads here
└── complete/        ← Hard links go here, SeedSync watches this directory
```

:::tip
This setup also solves the common problem of setting up SeedSync on a seedbox that already has many existing files. Since only newly completed downloads get hard-linked into the completion directory, SeedSync won't try to sync your entire library.
:::

## Dashboard

The Dashboard lists files and folders on the remote server and the local machine. Select a row to reveal its action buttons:

- **Queue** — start transferring the item from the seedbox.
- **Stop** — stop a queued or in-progress transfer.
- **Extract** — extract a downloaded archive.
- **Validate** — checksum-compare the local copy against the remote (needs the file on both sides).
- **Delete Local** — remove the item **entirely** from the local machine. The remote copy is untouched, so it can be re-queued later. An item can't be queued while a Delete Local or Cleanup Local of it, or of something inside or above it, is still running.
- **Cleanup Local** *(folders only)* — remove only **local-only content** inside a folder: files and subfolders that exist on the local machine but no longer exist on the seedbox (extraction leftovers, samples the remote reaped, stray files). Everything still mirrored on the remote is kept, and the folder itself is never removed.
- **Delete Remote** — remove the item from the seedbox.
- **Multi-select** files using checkboxes, then apply bulk actions (queue, stop, delete).

While an item is queued or downloading, another Queue, Extract, Validate, Delete and Cleanup of it are refused. This already applies in the moment before the Dashboard shows the new transfer (about a second, longer while lftp is not responding): these commands are then refused with a "was just queued" message, also for anything inside or above the item.

Validate is also refused while the item, or something in it, is being moved out of staging. Delete Remote is refused while the item, or the folder it is in, is being validated or waits for its validation.

An automatic Queue waits for a running download of the item, or of something in it, and then fetches what is still missing. Stopping that download cancels the waiting Queue.

### Cleanup Local vs Delete Local

| | Delete Local | Cleanup Local |
|---|---|---|
| Removes | the whole local folder | only content missing from the remote |
| Mirrored files | deleted | kept |
| Works on | files and folders | folders only |

Cleanup Local decides what is "local-only" by comparing against the seedbox listing, so it is deliberately unavailable when that comparison can't be trusted:

- the folder itself no longer exists on the remote (everything would count as local-only — use Delete Local instead), or
- the remote scan is failing (seedbox unreachable), or
- the folder simply has no local-only content.

In those cases the button is disabled. Deletions are double-click confirmed, like the delete buttons.

Cleanup Local refuses a folder that is, or sits below, a symlink to somewhere outside the download folder: nothing is removed and an error message is shown.

When two path pairs use the same local folder, Cleanup Local is also refused, with an error message, for a folder the other pair has or had (downloaded earlier, its remote copy since deleted), and while the other pair's remote listing is not available yet: what is missing from one pair's remote may be the other's download. Delete Local still works.

A path pair doesn't run in its local folder while it is disabled, or until the next restart if it is new, was just enabled or had its Local Path changed. The folder isn't scanned for it then, so SeedSync can't tell which files are its. Cleanup Local is refused, with an error message, for a folder that is inside, contains, or is the local folder of such a pair. Restart if the pair is new, was just enabled or had its Local Path changed. If you no longer need it, delete it or change its folder.

### Nested folder navigation

By default the Dashboard works on top-level items only: queueing a folder transfers everything in it. Turn on **Settings → Other Settings → Enable nested folder navigation** to work inside folders.

With it on:

- Folders expand in place, and sorting applies inside each folder.
- A nested file or folder can be **queued**, **stopped**, and **deleted** (local or remote) by itself, without touching the rest of its parent.
- Checking a folder checks everything in it; a folder with only some items checked shows a partial checkbox.
- A folder with a nested download running shows **Nested Files Downloading** and offers **Stop Nested Downloads**, which stops every nested download under it.
- Queue, delete and cleanup are refused while they would collide with a running download above or below the item.

**Extract** and **Validate** are not available on nested items; use them on the top-level folder.

With the [staging directory](./configuration.md#staging-directory) on, a nested download lands in staging and is moved to the final folder once all of its files are complete. A stopped nested download stays in staging until it is queued again or deleted. So does one, stopped or finished, whose remote copy is gone before it is moved: it stays listed, and Delete Local on it removes it.

Extracting the top-level folder leaves such an item out, except in two cases. Extraction then tries an archive in it, and fails if that is only partly downloaded:

- The top-level folder was queued too, and its own download is still in staging.
- The archive is in a folder that was itself queued as a nested download, and the final folder or the remote still has that folder too.

There are cases where the item can't be removed from the Dashboard directly:

- **Its folders** can be used to remove it too, but not one that is still on the remote and has nothing in the final folder: Delete Local and Cleanup Local are refused there with "does not exist locally". Delete the item itself. With nested folder navigation off, turn it on for that, or delete the item from the staging folder by hand.
- **If its top-level folder was downloaded earlier** and is by now gone from both the final folder and the remote, the item can be hidden until SeedSync is restarted.

Cleanup Local on a folder that is in both places removes it along with the other local-only content.

## AutoQueue

AutoQueue can automatically queue new files discovered on the remote server.

- **Patterns only** lets you limit auto-queueing to specific matches.
- **Auto extract** automatically extracts archives after download completes.
- **Delete from remote after download** automatically removes files from the remote server after download, keeping your seedbox from filling up. When both auto-extract and delete-from-remote are enabled, extraction runs before deletion. With auto-validate on, deletion waits for validation to pass instead. The remote copy is kept if any file in the item is larger locally than on the remote server; see [AutoQueue settings](./configuration.md#autoqueue).
- An automatic queue waits for a running Cleanup Local of the item, or a Delete Local or Cleanup Local of something inside it, to end; it is skipped if the item itself is being deleted locally, so queue it by hand if you still want it.
- Patterns are managed from the AutoQueue page.

## Staging Directory

If you have a fast disk (NVMe/SSD) with limited space and a larger slow disk (HDD) for long-term storage, enable the staging directory feature under Settings. Downloads and extraction happen on the fast disk, then completed files are automatically moved to your final downloads folder for the Arrs or other tools to pick up.

See [Configuration](./configuration.md#staging-directory) for setup details.

## Dark Mode

Use the theme toggle in the navbar to switch between light and dark mode. Your preference is saved in the browser.

## Language

Use the **Language** selector in the sidebar to switch the interface between English and French. Dates and file sizes follow the language, and the choice is saved in the browser. Log contents and error text from the server are shown as they are, in English.

## Logs

The Logs page provides real-time streaming logs. Use it to diagnose connectivity or permission issues.

You can also query historical logs with search and level filters via the log query interface.

## Remote Diagnostics

On first connection to a remote server, SeedSync automatically runs diagnostics and logs useful information about the server environment (shell, LFTP version, disk space, etc.). Check the Logs page after initial setup to review.

## Path Pairs

If you sync from multiple remote directories, configure **Path Pairs** in Settings. Each pair runs its own LFTP and scanner instance. See [Configuration](./configuration.md#path-pairs) for details.

## Integrity Check

SeedSync can verify downloaded files match their remote originals using checksums.

- **Inline verification** runs automatically during transfer (enabled by default via LFTP's `xfer:verify`).
- **Post-download validation** is an optional second check that compares checksums via SSH after the file is on disk. It checks every remote file; local-only files, and excluded files that were not downloaded, are ignored. Enable it in Settings under **Integrity Check**.

When post-download validation is enabled, a **Validate** button appears next to downloaded files. Click it to verify a file on demand. Files are marked **Validated** or **Corrupt** based on the result. With auto-validate and **Delete from remote after download** both on, the remote copy is deleted only once the file is **Validated**.

See [Configuration](./configuration.md#integrity-check) for setup details.

## Settings

All connection, path, and automation options live under Settings. Changes take effect after a restart.
