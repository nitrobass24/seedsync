---
title: Configuration
---

SeedSync stores its state and settings in `/config` inside the container. Mount this to persist settings across updates.

```bash
-v /path/to/config:/config
```

## Web UI settings

Open the UI and fill out the Settings page:

- **Remote Server**: SSH hostname or IP
- **Remote Port**: SSH port, defaults to `22`. This is the **SSH/SFTP control port** and is **always used for scanning** (file discovery). When the transfer protocol is `sftp`, it is also the port used for transfers. It is **not** the FTPS port — see [Transfer Protocol (FTPS)](#transfer-protocol-ftps) below.
- **Username**: Remote SSH user
- **Password or SSH Key**: Use key-based auth when possible. The key is used for everything that goes over SSH, including SFTP transfers. FTPS transfers always need the password, also when key-based auth is on.
- **Remote Path**: Path on the server to sync
- **Local Path**: Must be `/downloads` inside the container
- **Server Script Path**: Directory on the remote server where SeedSync copies its scanner utility. Defaults to `/tmp`. Some seedbox providers restrict writes to `/tmp` — if you see an SCP permission error on startup, change this to a directory you own (e.g. `~` or `~/.local`).
- **Remote Python Path**: Path to the Python 3 binary on the remote server. Leave empty to use the default `python3`. Set this if your seedbox has a custom Python install (e.g. `~/python3/bin/python3`).

## Transfer Protocol (FTPS)

By default SeedSync transfers files over **SFTP** (the SSH file-transfer protocol). You can optionally switch the transfer protocol to **FTPS** (FTP over TLS), which on high-latency links can reach significantly higher throughput than SFTP because it sidesteps the SSH layer and lets the raw TCP window autotune to the link's bandwidth-delay product.

These options live in the main Settings page:

- **Transfer Protocol**: `sftp` (default) or `ftps`. Selects how bulk file transfers are moved. Requires a restart to take effect.
- **Remote FTP Port**: The FTPS port on the remote server, defaults to `21`. **Only used when Transfer Protocol is `ftps`.** This is distinct from **Remote Port** (SSH); the two are almost always different (`21` vs `22`).
- **Verify FTPS Certificate**: Whether to validate the server's TLS certificate. **Off by default** — see the security note below. Requires a restart to take effect.

:::important Scanning always uses SSH
FTPS has no remote command execution, so SeedSync **always** discovers files (scans the remote directory) over SSH using your **Remote Server**, **Remote Port**, and credentials — regardless of the transfer protocol. This means FTPS mode is a hybrid: you need **both** working SSH access (for scanning) **and** working FTPS access (for transfers). Virtually all seedboxes offer both.

FTPS has no key login. With **Use password-less key-based authentication** on, SeedSync uses the key for SSH and the **Server Password** for FTPS, so fill in the password as well.

```
File discovery / scan  ── always ──▶  SSH   (Remote Port, e.g. 22)
Bulk file transfer     ── toggle ──▶  SFTP (Remote Port) | FTPS (Remote FTP Port, e.g. 21)
```

If scanning works (files appear in the dashboard) but transfers never start, the FTPS side is the likely culprit — see the [FAQ](./faq.md#ftps-transfers-never-start-but-scanning-works).
:::

### FTPS performance tuning differs from SFTP

Selecting `ftps` does not change your [Connections](#connections) settings: SeedSync passes the same values to LFTP for both protocols. Consider adjusting them when you switch. The two protocols want opposite shapes:

- **SFTP** needs many connections with heavy per-file parallelism (pget) to beat its per-stream cap.
- **FTPS** wants **file-level parallelism with low per-file connection counts** (pget-n of 1–2) and is actively hurt by pget-heavy configs.

The only LFTP settings that FTPS mode sets itself are the ones that secure and open the connection: TLS is required (explicit `AUTH TLS`), the data channel is encrypted, passive mode is on, and certificate checking follows **Verify FTPS Certificate**.

:::note Per-pair connection limit caveat
**Max Total Connections** applies **per LFTP instance** (per enabled path pair), and its default of `0` means no limit. If you set a limit, *N* enabled path pairs that transfer from the same FTPS account can together open up to *N* × that limit. Some seedbox providers enforce a per-account FTP connection cap; if late transfers stall or drop to a crawl, set **Max Total Connections** to a non-zero value (or lower the one you have), or reduce the number of enabled pairs.
:::

### FTPS certificate verification (security)

**Certificate verification is OFF by default.** The data channel is always TLS-encrypted, but with verification off SeedSync does **not** authenticate the server's certificate. This is **encryption without authentication**: an attacker positioned between SeedSync and the seedbox could present any certificate (a man-in-the-middle) and intercept the credential exchange. This is a real downgrade compared to SFTP, which authenticates the server via its SSH host key.

The default is off because many seedboxes ship self-signed or hostname-mismatched certificates that would otherwise fail validation. With verification off, SeedSync logs a `WARNING` each time it starts or restarts an LFTP process (one per enabled path pair), not for each transfer. At start-up it appears only in the container output (`docker logs`), not on the Logs page. After a restart of an LFTP process it is logged only when **Log Level** is `WARNING` or lower.

**Remediation — to close the MITM exposure, do one of the following:**

- Use a server with a properly-issued (CA-signed, hostname-matching) certificate, then enable **Verify FTPS Certificate**.
- If your provider's certificate validates, simply enable **Verify FTPS Certificate**.

If you cannot enable verification, treat the connection as encrypted-but-unauthenticated and weigh that against your threat model.

:::note FTPS tuning was validated on a specific lftp build
The FTPS advice under [FTPS performance tuning](#ftps-performance-tuning-differs-from-sftp) was measured against Homebrew lftp 4.9.3, not the Alpine lftp shipped in the container image. If you see worse-than-expected FTPS throughput, the conservative fallback is to keep per-file connection counts low (`pget-n` of 1) and rely on file-level parallelism rather than raising pget.
:::

## Path Pairs

Path pairs let you sync from multiple remote directories independently. Each pair has its own remote path, local path, and settings.

To configure, go to **Settings → Path Pairs** and add entries. Each pair supports:

- **Name**: Display label for the pair
- **Remote Path**: Directory on the remote server
- **Local Path**: Directory inside the container (must be under `/downloads`)
- **Enabled**: Toggle the pair on or off
- **Auto Queue**: Automatically queue new files found in this pair's remote path

When path pairs are active, the legacy Remote Path and Local Path fields in the main settings are disabled. The main AutoQueue **Enabled** setting is also overridden: each pair's **Auto Queue** toggle decides.

When upgrading from a version without path pairs, SeedSync creates a pair named `Default` from the main Remote Path and Local Path. Its **Auto Queue** starts with the value of the main AutoQueue **Enabled** setting.

Two enabled pairs can use the same Local Path, also when one reaches it through a symlink. A file there that neither pair has on its remote or has downloaded is shown once. Using **Delete Local** on an item in one pair holds the other pair's automatic remote delete of the same item until that pair's local folder has been scanned again, and **Cleanup Local** is refused for a folder the other pair has or had (see [Cleanup Local vs Delete Local](./usage.md#cleanup-local-vs-delete-local)).

:::tip
Each path pair runs its own LFTP and scanner instance, so downloads and scanning happen independently per pair.
:::

## Exclude Patterns

Exclude patterns filter out files on the remote server before they appear in the dashboard or get auto-queued. Patterns use glob syntax:

- `*.nfo` — skip all `.nfo` files
- `Sample/` — skip directories named `Sample`
- `*.txt` — skip all `.txt` files

Set them in **Settings → File Discovery → Exclude Patterns**, separated by commas. This is one global setting that applies to every path pair; patterns cannot be set per pair.

## Connections

- **Max Parallel Downloads**: Number of items downloading simultaneously
- **Max Total Connections**: Overall connection limit (`0` = unlimited)
- **Max Connections Per File (Single-File)**: Number of connections used to download a single file, defaults to `20`. (`pget:default-n`)
- **Max Connections Per File (Directory)**: Number of connections used for each file in a directory download, defaults to `20`. (`mirror:use-pget-n`)
- **Max Parallel Files**: Number of files fetched in parallel within a directory download
- **Rename unfinished files**: Downloading files get a `.lftp` extension
- **Bandwidth Limit**: Cap download speed with values like `500K`, `2M`, or raw bytes/sec. Set to `0` or leave empty for unlimited.

:::note
These values are used for both [transfer protocols](#transfer-protocol-ftps), `sftp` and `ftps`. If you use `ftps`, see [FTPS performance tuning](#ftps-performance-tuning-differs-from-sftp) for what to change.
:::

## Integrity Check

SeedSync can verify that downloaded files match their remote originals. There are two independent mechanisms:

### Transfer verification (inline)

- **Verify transfers inline (recommended)**: When enabled, LFTP compares checksums during the download itself, catching corruption in real-time. Enabled by default.

### Post-download validation

Validation checks that every remote file is present locally with a matching checksum. Files that exist only locally (such as extracted archive contents) and files that were not downloaded because they match the [exclude patterns](#exclude-patterns) are ignored.

- **Enable post-download validation**: Enables a separate validation step after download completes, comparing local and remote checksums via SSH. Disabled by default.
- **Auto-validate after download**: Automatically queue files for validation when their download finishes. Requires post-download validation to be enabled.
- **Hash Algorithm**: Algorithm used for both inline verification and post-download validation. Options: `md5`, `sha1`, `sha256`.

Once post-download validation is enabled, a **Validate** button appears next to downloaded files in the dashboard. Click it to manually verify a file at any time. Files show a status of **Validated** (checksum match) or **Corrupt** (mismatch). While a file or folder is being validated, it and anything inside it can't be queued. An automatic validation that can't complete, for example because the server is unreachable, is retried after a minute, then at growing intervals of up to 30 minutes.

With **Auto-validate after download** on, files that are already **Downloaded** and still have a remote copy are also checked in the background, one at a time, after a restart or when the setting is switched on. New downloads are checked first. If **Delete from remote after download** is on too, their remote copies are deleted once they pass.

:::note
With **Delete from remote after download** on, the remote copy is never deleted automatically while a check is pending or while the file is **Corrupt**, and a check that passes, automatic or manual, allows the delete. With **Auto-validate after download** also on, only a passed check allows it: if the check fails or can't complete, the remote copy is kept. Once the remote copy is gone, the file can't be validated again.

With auto-validate off, queueing a **Corrupt** file again doesn't clear the status by itself. Either run **Validate** and have it pass, or use **Delete Local** and then queue it for a full new download. A manual pass allows the remote copy to be deleted, but doesn't start auto-extract; extract the archives by hand.

Files that are already **Validated** and still have a remote copy count as passed: with **Delete from remote after download** on, their remote copies can be deleted when SeedSync starts. That happens only if the first remote scan finishes before, or together with, the first local one; otherwise they stay.
:::

## Logging

- **Verbose LFTP Logging**: Enable detailed LFTP transfer logging for troubleshooting. Off by default.

## AutoQueue

- **Enabled**: Automatically queue new remote files
- **Patterns only**: Only queue items that match patterns
- **Auto extract**: Extract archives after download
- **Delete from remote after download**: Automatically delete files from the remote server after a successful download. When used with auto-extract, extraction runs first. When used with auto-validate, deletion waits for [validation](#post-download-validation) to pass instead. The remote copy is kept if any file in the item is larger locally than on the remote server: it may have been replaced there by a smaller version. While the item shows as **Downloaded**, **Extracted** or **Validated**, that version isn't downloaded automatically; to get it, use **Delete Local** and queue the item again. A file that grew locally after the download, for example from edited tags or an archive that extracted over it, keeps its remote copy too; use **Delete Remote** to remove it.

## Staging Directory

Use a fast staging disk (e.g. NVMe) for downloads and extraction, then automatically move completed files to your final downloads folder.

- **Use staging directory**: Enable or disable the staging workflow
- **Staging Path**: Path inside the container where files are temporarily downloaded and extracted

When enabled, the download flow becomes:

1. LFTP downloads to the **staging path** (fast disk)
2. Archives are extracted **in staging** (fast disk)
3. Completed files are moved to `/downloads` (final location)
4. Staging copy is deleted after size verification

With **Delete from remote after download** on, the remote copy is deleted only after the whole item has left the staging folder. It is kept while any file of the item is still there, also when a move fails or is refused, or when part of the folder is still being downloaded there. **Delete Remote** does not wait.

If a move fails, it is tried again up to three times, and again after a restart. Until it succeeds the item shows as **Move Failed**. To give up on it, use **Delete Local**: it removes the item from the staging folder and from the final folder, including an older copy there, and keeps the remote copy.

**Delete Local** is refused with `Cannot delete '<name>'` if a **Move Failed** item is in both folders and its remote copy is gone, or another path pair may have files of it in the final folder: the copy in staging may be the only complete one. Fix what made the move fail, such as a full disk, and restart SeedSync so that the move can finish. To give up on the item instead, remove its copy from the staging folder by hand, then use **Delete Local** for the one in the final folder. In a shared folder that one may be the other pair's.

A download is never moved and extracted at the same time. The move waits for an extraction to end, also when validation passes first, and **Extract** is refused while the move is running.

A finished download is **not** moved when the move would replace a file in the final folder with a smaller or unfinished one, such as a partial copy left in staging over a complete copy that is already there. The log then has a warning, `Not moving '<name>' out of staging: '<file>' is not known to be complete there`, and the download stays in staging until it is queued again or deleted. A smaller new version of a file does move once a scan of the staging folder, taken after its download ended, has seen it at the size the seedbox lists.

:::tip
Mount your fast disk as a Docker volume and set the staging path in the UI. For example:

```yaml
volumes:
  - /mnt/nvme/staging:/staging
  - /mnt/hdd/downloads:/downloads
```

Then set **Staging Path** to `/staging` in Settings.
:::

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `PUID` | 1000 | User ID for file ownership |
| `PGID` | 1000 | Group ID for file ownership |
| `UMASK` | *(unset)* | Permission mask for downloaded files and directories: files get `0666 & ~UMASK`, directories `0777 & ~UMASK` (e.g. `002` → 775/664, `000` → 777/666). Applied by SeedSync when a download completes, because lftp itself creates 664/775 at most. Unset: lftp's defaults, 644/755 under the container's default umask. |
| `LOGDIR` | `/config/logs` | Directory for rotating log files, read by the web UI's Logs page. Logs always go to `docker logs` too. Set to an empty string to disable file logging. Ignored if the container command already passes `--logdir`. |

## Volumes

| Path | Description |
| --- | --- |
| `/config` | Settings, state, and logs |
| `/downloads` | Local download destination |

## Ports

| Port | Description |
| --- | --- |
| `8800` | Web UI |

## Advanced LFTP

These settings are collapsed by default under **Advanced LFTP** in the Settings page. They map directly to LFTP configuration options and are useful for tuning performance on fast or unreliable links.

- **Socket Buffer Size**: Socket buffer size. Supports suffixes like `8M`, `16M`. Larger values improve throughput on fast links. (`net:socket-buffer`)
- **Min Chunk Size**: Minimum chunk size for parallel file downloads. Supports suffixes like `100M`. (`pget:min-chunk-size`)
- **SFTP Packets In Flight**: Number of SFTP read requests kept in flight per connection, defaults to `128` (LFTP's own default is `16`). Higher values greatly improve throughput on high-latency links. Only applies to SFTP transfers. (`sftp:max-packets-in-flight`)
- **SFTP Read Size**: Size of each SFTP read request in bytes, defaults to `131072` (LFTP's own default is 32K). Per-connection throughput is capped near (packets in flight × read size) ÷ round-trip time, so on a slow-feeling high-latency link raise these two before adding connections. Only applies to SFTP transfers. (`sftp:size-read`)
- **Parallel Directories**: Download directory contents in parallel rather than sequentially. (`mirror:parallel-directories`)
- **Network Timeout (s)**: Seconds to wait for network operations before timing out. (`net:timeout`)
- **Max Retries**: Maximum number of retries on network errors. `0` for unlimited. (`net:max-retries`)
- **Reconnect Interval Base (s)**: Base delay in seconds before reconnecting after a failure. (`net:reconnect-interval-base`)
- **Reconnect Interval Multiplier**: Multiplier applied to the reconnect delay after each consecutive failure. (`net:reconnect-interval-multiplier`)

## Integrations (Sonarr / Radarr)

SeedSync can notify Sonarr and Radarr when a download completes, triggering an automatic import scan so your media library updates immediately.

### Setup

1. Go to **Settings → Integrations**
2. Enable the integration (Sonarr, Radarr, or both)
3. Enter the base URL (e.g. `http://sonarr:8989` or `http://radarr:7878`)
4. Enter the API key (found in the Arr app under **Settings → General → API Key**)
5. Click **Test Connection** to verify

### How it works

When a file transitions to the **Downloaded** state, and again when it becomes **Validated**, SeedSync sends a `POST` to the Arr app's command API:

| App | Endpoint | Command |
| --- | --- | --- |
| Sonarr | `POST /api/v3/command` | `DownloadedEpisodesScan` |
| Radarr | `POST /api/v3/command` | `DownloadedMoviesScan` |

The request includes the absolute local path of the downloaded file, so the Arr app scans only that path instead of the entire download directory.

Notifications are fire-and-forget — they run in background threads and never block the download pipeline. Failed notifications are logged as warnings.

:::tip
If you run SeedSync and Arr apps in Docker, use the Docker service name as the host (e.g. `http://sonarr:8989`) and make sure all containers share a Docker network.
:::

:::note
The local path sent to the Arr app is the path **inside the SeedSync container**. If your Arr app sees a different mount path for the same files, configure a [remote path mapping](https://wiki.servarr.com/sonarr/settings#remote-path-mappings) in the Arr app.
:::

### Configuration reference

| Setting | Description |
| --- | --- |
| **Enable Sonarr/Radarr integration** | Toggle notifications on or off |
| **URL** | Base URL of the Arr app (e.g. `http://localhost:8989`) |
| **API Key** | Arr app API key (masked in the UI) |

## Webhooks

SeedSync can send HTTP POST notifications when file events occur. Configure the webhook URL in Settings under **Notifications**.

### Events

| Event | Trigger |
| --- | --- |
| `download_complete` | File finished downloading |
| `extraction_complete` | Archive extraction succeeded |
| `extraction_failed` | Archive extraction failed |
| `delete_complete` | File deleted |

Each event can be individually enabled or disabled via the checkboxes in Settings.

### Payload

Webhook requests are `POST` with `Content-Type: application/json`:

```json
{
  "event_type": "download_complete",
  "filename": "Movie.2024.mkv",
  "timestamp": "2024-01-15T12:34:56.789012+00:00",
  "pair_id": "abc123",
  "path": "Movie.2024.mkv"
}
```

| Field | Description |
| --- | --- |
| `event_type` | One of the event types above |
| `filename` | Name of the file or directory |
| `timestamp` | UTC ISO 8601 timestamp |
| `pair_id` | Path pair ID (omitted if not using path pairs) |
| `path` | Relative file path within the download directory |

## Advanced config file

SeedSync reads settings from `/config/settings.cfg`. You can edit it directly if needed, but the UI is preferred for most setups. Stop the container before editing: SeedSync writes its settings back to this file while running and when it exits.

### Damaged files

SeedSync does not replace a saved file that is damaged or that it can't read, for example one that isn't valid JSON or UTF-8, or a `settings.cfg` that is cut off or where a setting or section appears twice.

- **`settings.cfg`**: SeedSync does not start. The container log names the file and the problem.
- **`path_pairs.json`, `integrations.json`, `controller.persist` or `autoqueue.persist`**: the web UI starts, but syncing stays stopped and nothing can be saved. A banner names the file and the problem.

If the message says the file can't be read, the file itself may be fine: check its owner and permissions against `PUID` and `PGID`. Otherwise repair the file, or restore a copy from `/config/backups`. Then restart SeedSync.

Removing the file also works, but SeedSync then starts without what was in it:

- **`settings.cfg`**: all settings are lost, and the web UI has no API key.
- **`path_pairs.json`**: the pairs are lost. If `settings.cfg` still has paths from before path pairs, SeedSync makes a new "Default" pair from them. New pairs don't take over the old pairs' history, even with the same folders, so files can be queued again.
- **`integrations.json`**: the Sonarr and Radarr connections are lost, and pairs that used them can't be edited.
- **`controller.persist`**: SeedSync no longer knows what it has downloaded, so it can queue files again, or delete remote copies if auto-delete is on.
- **`autoqueue.persist`**: the auto-queue patterns are lost.

An empty `settings.cfg` counts as a first run, and gets default settings.
