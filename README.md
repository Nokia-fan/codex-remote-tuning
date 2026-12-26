# Codex Remote Tuning

**English** · [简体中文](README.zh-CN.md)

Independent host-side tools for a specific problem. A mobile conversation can show messages while the model picker spins, or a large history page can delay tiny replies. Measure those paths separately before changing anything.

**Start with diagnostics.** No login script, public port, proxy change, analytics, cloud upload or background timer. No guarantee of mobile latency or service availability. This project has no affiliation with OpenAI.

## Quick start

Use your existing paired host under the same Linux user that runs Codex. No sudo. Install Python 3.11+ with venv, SQLite JSON support, and Git. Use a local Linux filesystem.

```sh
git clone https://github.com/Nokia-fan/codex-remote-tuning.git
cd codex-remote-tuning
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -IB test_diagnostics.py
.venv/bin/python -IB picker.py
.venv/bin/python -IB pages.py
```

Run these checks once while healthy and again during a stall. No Codex installation is needed for the four diagnostic tests. The live tools expect the default ~/.codex layout. Do not point them at an untrusted socket or database.

| Tool or result | Interpretation and next action |
|---|---|
| picker.py | One local Unix socket session. Requests remote state, visible models, configuration, collaboration modes and provider capabilities concurrently. Eight-second total deadline. The daemon may contact its configured provider. It may reuse a cached list. No generation or forced refresh. |
| connected and model/list ok | Check count, defaults and more. Only the first page is counted. If the picker still spins, reopen that view and compare with a second client. This test cannot see the tablet UI. |
| empty, error, timeout | Compare individual methods. A slow config call can coexist with a fast model list. A missing experimental method may indicate a version mismatch. Check the signed-in workspace and connectivity before considering reauthentication. Avoid restarting active jobs. |
| missing_socket or unavailable | Check the local app server, default home, OS, user and aiohttp installation. Picker exit codes are 0 for healthy checks, 1 for incomplete or unhealthy checks and 2 for a missing socket. |
| pages.py | Reads logs_2.sqlite in read-only mode. Reports retained page writes from the last 900 seconds. Null statistics or zero retained rows give no evidence of success or failure. Log retention varies. |
| max_after_read_ms | Estimated interval from a matched page read completion to write completion, including preparation and queueing. Compare with max_write_ms cautiously. The maxima can belong to different requests. IDs may be reused. Neither measures delivery or rendering. |

The tools emit aggregate JSON without original request IDs, message bodies, paths, credentials or model names. Do not publish raw logs or database copies. For a bug report, include OS, app-server version, client type, time zone, aggregate results and whether single-task and concurrent runs differ.

## What worked on the test host

Arch Linux x86-64, 16 GB class RAM, NVMe for local history, Python 3.14, aiohttp 3.14, NumPy 2.5, OpenCV 5.1, pngquant 3.0.3, iOS/iPadOS remote use. The CLI was 0.179.0 while the managed server was 0.180.0. Check the server version independently.

1. Keep long reusable scripts on the host. Pass short parameters. Capture bulky output locally and return the relevant lines, including failure context. Avoid embedding binary data in commands.
2. Keep full-resolution files accessible through a supported attachment mechanism. Test a direct host path only with a trusted client that can open it. Avoid publishing private files to solve a broken preview.
3. Use native deferred loading when the client supports it. See the [app-server protocol](https://developers.openai.com/codex/app-server/). A host probe cannot enable a client control.
4. Separate bulk transfers from interactive work when possible. Compare the same workload before changing network settings. Avoid reconnect loops.

In a network-isolated copy, 20 concurrent history requests including seven image lookups returned 35.89 MB of serialized JSON before previews and 5.86 MB after. Some windows overlap. The response digests matched the baseline after restoration. This is one image-heavy workload, not a speed guarantee or a benchmark of 20 simultaneous model jobs.

## Optional experimental PNG previews

**Risk of data loss.** This modifies an undocumented SQLite history projection. Use only on a disposable copy first, with an independent consistent backup. No automatic install. Default status mode is read-only. Do not run alongside a different history writer or another preview installation. The tool refuses root. Only Linux inotify, local WAL storage, managed versions 0.179.0 and 0.180.0 with the exact tested schema are supported. Unknown upgrades can block both conversion and restoration. Restore before upgrading. Never disable version or schema checks just to make it run.

Eligible unarchived paginated mobile-origin chats use inline previews for completed generated PNGs of 512 KiB to 12 MiB that pass file and quality checks. The original file must equal the saved data. The long edge is capped at 640 pixels. The script leaves original files and session logs alone. **Saving from chat on either device may save a smaller, palette-reduced image.** Backups under ~/.local/state/codex-remote-tuning include private PNG bytes and identifiers, survive chat deletion and are not encrypted by this tool. Review retention separately. Conversion stops near 4 GiB backup size or below 6 GiB free.

Install pngquant from a trusted package source. Verify its provenance independently before pinning the digest. On a local executable filesystem, copy the trusted binary as a regular file owned by you. Set these variables in each shell. No encoder binary is shipped.

```sh
.venv/bin/python -m pip install numpy opencv-python-headless
install -d -m 700 "$HOME/.local/state/codex-remote-tuning"
export PREVIEW_PNGQUANT="$HOME/.local/state/codex-remote-tuning/pngquant"
install -m 700 "$(command -v pngquant)" "$PREVIEW_PNGQUANT"
export PREVIEW_SHA256="$(sha256sum "$PREVIEW_PNGQUANT" | cut -d ' ' -f1)"
export TMPDIR="$HOME/.cache"
mkdir -p "$TMPDIR"
.venv/bin/python -IB test_preview.py
.venv/bin/python -IB preview.py status
```

Expect 16 synthetic tests, no skips. Without the encoder variables the preview suite skips. Use an isolated test account or VM with a compatible copy, no real credentials and the same absolute paths as the original host. Never overwrite a live database to create a fixture. Verify that original PNGs, dimensions, transparency, recent pages and restoration work there before deciding whether to deploy.

```sh
# One pass, then verify and restore before testing the foreground watcher.
.venv/bin/python -IB preview.py apply --allow-cache-write
.venv/bin/python -IB preview.py status
.venv/bin/python -IB preview.py restore --allow-cache-write
# Optional foreground mode. Stop with Ctrl+C before restoring.
.venv/bin/python -IB preview.py watch --allow-cache-write
```

Stopping the watcher leaves previews in place. Run restore separately. It verifies the backup and only replaces entries still matching the preview digest. Changed or deleted rows are skipped. Exit 3 indicates lock contention, 4 skipped restoration entries, 5 busy one-pass work and 78 a guard failure. Keep backups until verified. The watcher groups ready events by thread and retries late writes with bounded delays. It does not intercept network traffic.

## Regional and platform limits

The code contains no country-specific server, IP address, DNS service, package mirror or hardcoded time zone. Use approved package sources and existing authorized access in your region. Service availability, supported clients, organizational policies and network conditions vary. No regional bypass is provided. Windows, macOS, Android hosts, custom storage layouts and network filesystems have not been validated. The mobile device itself needs no Python installation.
