# Codex Remote Tuning

**English** · [简体中文](README.zh-CN.md)

A mobile client can lose a connection while its host still reports `connected`. This independent toolkit checks the local model picker, history page timing, disconnect warnings and whether a message reached the host. It can also batch command output to reduce notification volume. Run it on the paired Linux host. The phone needs no software changes.

**If a send times out, check the conversation and pending inputs before retrying.** Publishing, deploying or modifying files twice may have consequences. These diagnostics never send, retry or delete a message. They add no service, listener, login, proxy, telemetry or upload. The optional command and image cache experiments below have separate write risks. This project is unaffiliated with OpenAI.

## Quick start

Use the ordinary user running Codex, a local filesystem, Git and Python 3.11+ with venv and SQLite. Live checks expect a trusted default `~/.codex` installation. No administrator access is needed. The tests use temporary fixtures without a Codex account.

```sh
git clone https://github.com/Nokia-fan/codex-remote-tuning.git
cd codex-remote-tuning
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -IB test_diagnostics.py
.venv/bin/python -IB test_pages.py
python3 -IB test_pressure.py
python3 -IB test_watch.py
python3 -IB test_space.py
python3 -IB test_thread_load.py
python3 -IB test_scratch.py
.venv/bin/python -IB test_actions.py
.venv/bin/python -IB test_receipts.py
python3 -IB test_receipt_summary.py
.venv/bin/python -IB test_output.py
.venv/bin/python -IB picker.py
.venv/bin/python -IB pages.py
```

For a quick check without installing packages, `python3 -IB pages.py` and the history-only mode of `receipts.py` use the Python standard library. The picker and queue checks require aiohttp. Compare a healthy run with a stall, first with one conversation and then with parallel tasks.

| Symptom | First check |
|---|---|
| The send button times out or a task looks lost | Check for a saved or pending input with `receipts.py`. Verify the actual result separately. |
| Switching conversations stalls, or a connection expires | Start `pages.py --watch-seconds 180 --by-minute` before reproducing it. Look for slow small pages and queue disconnects. |
| Conversation text works but the model picker spins | Run `picker.py`. Compare the model list and configuration timings. |
| Images are blank or slow | Open a trusted original file link first. Check the project setting below before considering preview conversion. |

The page tests include an in-memory load test with 120,000 synthetic notifications, five queue disconnects and overlapping request IDs across eight simulated processes. It checks that 300 incremental reads match a single pass, including minute boundaries. It measures counting accuracy only. No model tasks or network connections are used in this test.

## Which conversation should I check first?

Run `python3 -IB thread_load.py --minutes 30` soon after a stall. It groups recent resume events on the host, ranks up to six candidates by frequency and keeps a slot for the newest eligible event when there is room. Use `--limit 12` to widen the sample. It checks up to 256 groups and excludes archived and non-paginated conversations. Output omits identifiers, paths, titles and message text. It uses the private SQLite layout tested with 0.180.0 and needs SQLite 3.43 or later for `octet_length`.

For each candidate, `first_bytes` and `largest_bytes` measure stored JSON in groups of 100, newest first, over at most 25,000 items. The biggest group’s main category can suggest where to investigate. The client may choose different cursors, defer images, fetch only one turn or receive additional framing. Automatic background resumes also count. An empty window or a repeated resume cannot establish a delivery failure.

After collecting the incident logs, add `--probe` to check one recent page per candidate through the existing local Unix socket with images deferred. This optional check uses aiohttp. Page data stays in memory. It adds local read traffic and may rotate diagnostic logs. It never resumes a conversation, starts a turn or retries a message. A successful local read leaves the network and device display untested. The check exits with 1 for unavailable history or a failed probe. An empty page is reported separately.

## Did the host receive my message?

Add `--summary` to any receipt command below for a Chinese summary instead of the default JSON. Prompts and exit codes are unchanged. Timings refer only to the latest history match. Unknown intervals are distinct from zero milliseconds.

Check the current project queue without providing a title or message. Substitute the exact host working directory.

```sh
python3 -IB receipts.py --project /path/to/project --pending
```

By default, this mode uses only local SQLite metadata for non-archived paginated conversations. It needs no network, running daemon or extra Python modules. The metadata check never selects the message body. `pending_inputs` and `threads_with_pending` count pending entries and conversations. `oldest_pending_ms` is the age of the oldest entry. It is null for an empty queue or unreliable timestamps. The other three counts group entries by the latest recorded turn in their conversation, running, finished or unknown. A running turn does not prove that a pending input was processed. An empty queue does not prove that a message arrived. The databases can change between reads.

This is a snapshot of the whole current queue for that directory. Use either `--project` or `--all-projects`. The `--pending` option excludes `--queue` and `--minutes`. Exit code 1 indicates partial information. Exit code 2 means the project was not found, a required database was unavailable or the options were invalid. Never treat missing information as a zero count. Use the checks below to match a specific message before considering a retry.

If sending keeps timing out across projects, use these host-wide checks. The second opts in to reading input content in memory. Add `--summary` for Chinese output.

```sh
python3 -IB receipts.py --pending --all-projects
python3 -IB receipts.py --pending --all-projects --compare-saved
```

`--compare-saved` compares entire text-bearing inputs to saved messages in the same thread over the last hour. `saved_overlap` counts pending inputs with at least one exact match, multiple saved matches, and matches with a different client ID. The categories can overlap. Repetitions may be intentional. Check what actually ran before retrying. These checks never send, cancel or deduplicate.

The comparison uses the managed 0.180.0 SQLite layout. It limits selected queues to 40 inputs total, history to 128 messages per affected thread, individual payloads to 256 KiB and decoded source JSON to 8 MiB in total. Unsupported input shapes, image-only pending items, detected snapshot changes or exceeded limits can produce a partial report with `saved_overlap: null`. An unknown result or zero matches cannot establish delivery. A client draft may never have left the device.

Replace `/path/to/project` with the conversation's exact host working directory. Choose **one** command. The first prompts for a distinctive single line from your message. The second prompts for the exact conversation title first, then the line. Use the terminal prompts to keep both out of your shell history. The prompts hide input and reject an unsafe echo fallback. Use no secrets.

```sh
.venv/bin/python -IB receipts.py --project /path/to/project --minutes 30
.venv/bin/python -IB receipts.py --project /path/to/project --minutes 30 --queue
```

- `recorded` counts matching **user** messages in unarchived paginated histories under that directory, within the last 1–1440 minutes. Matching uses a case-sensitive substring in one text part. A zero can reflect a wrong path, short window, unsupported format or delayed storage. A positive count establishes a host record. Check the outcome before repeating an action.
- `latest` describes the most recent match. `later_reply_ms` and `later_command_ms` refer to subsequent entries in the same turn, which can contain other inputs. `creation_to_first_input_ms` is available for the earliest retained user input and can include typing time. None measure mobile delivery.
- `--queue` requires one unique title or name in that directory. It uses the local [queue listing API](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-protocol/src/protocol/common.rs) after initialization. It reads up to four pages of ten items, with a five-second deadline and a 4 MiB WebSocket message limit. `pending_matches` counts current matches, regardless of the history window. A nonzero count is a reason to wait.
- `same_input_different_id` counts pending entries with identical full input parts and distinct client message IDs relative to a recorded match. Repeated instructions can be intentional. History and the queue can change between reads. The tool takes no action.
- `queue` is `checked`, `not_checked` or `unavailable`. Only a completed check reports a numeric pending count. A missing socket, ambiguous title, invalid pagination or incomplete result must never be treated as an empty queue. Exit 0 means the requested checks completed, 1 means partial and 2 means invalid input or unavailable history or target.

## Where did the wait occur?

`pages.py` reads retained events in `logs_2.sqlite` in read-only mode. It defaults to the last 15 minutes. Use an explicit UTC offset for an incident, with an inclusive start and exclusive end. The following time is an example. Minute keys are in UTC and only include minutes with counted events.

```sh
.venv/bin/python -IB pages.py --at 2026-01-15T14:20:00+05:30 --minutes 3 --by-minute
.venv/bin/python -IB pages.py --watch-seconds 180 --by-minute
```

A snapshot covers 1–1440 minutes. If logs roll quickly, run the foreground watch for 1–3600 seconds. It polls new rows about every two seconds and prints one JSON report when it finishes. Ctrl+C during sampling returns a partial report. No report is saved automatically. Check `polls`, `poll_errors`, `log_resets` and `interrupted`. Exit 1 signals incomplete monitoring, 2 means the log could not be read or the arguments were invalid. Events can roll out between polls. Zeros and missing minutes cannot rule out failures.

| Result | Meaning |
|---|---|
| `queue_disconnects` | Explicit [outbound queue full disconnects](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/transport.rs). The affected connection could be any client. This queue carries replies and notifications, separate from pending user inputs. |
| `transport_warnings`, `resume_events` | Remote WebSocket warnings or errors outside page-write events, and responses being prepared for running conversation resumes. Several resumes can occur on one connection. |
| `ws_reader_disconnects`, `ws_writer_stops` | Counts of reader disconnect warnings and writer-stop messages. A single disconnect can produce both. Do not add these counters to estimate outages. |
| `ws_close_frames`, `ws_idle_timeouts`, `ws_pong_timeouts` | Subsets of reader disconnects identified from the [managed 0.180.0 reader](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/remote_control/websocket.rs#L1206-L1298). A received Close frame does not reveal why the connection ended. |
| `ws_connected`, `ws_recoveries`, `max_ws_recovery_ms` | Successful host connection events, matched reconnects and the longest interval in milliseconds. Initial connections count only in `ws_connected`. A match requires one reader disconnect and the next connection from the same process within 180 seconds. Missing process IDs, ambiguous pairs and gaps across detected log resets are excluded. Recovery belongs to the minute of the successful connection. The mobile client can take longer to recover. |
| `notifications`, `peak_notifications_per_second`, `text_deltas`, `command_deltas` | Host-wide logged [notification events](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/outgoing_message.rs), peak within one wall-clock second, assistant text fragments and command output fragments. These are event counts across clients. A burst alone cannot identify the affected device or prove the cause. |
| `busiest_before_disconnect` | For the disconnect with the most preceding notifications, summarizes the prior ten complete wall-clock seconds across minute boundaries. The disconnect second is counted separately. `span_seconds` is the overlap with the requested window and cannot guarantee log coverage. Returns `null` if no disconnect was observed. |
| `catalog_warnings`, `model_retries` | Model catalog and model request retry warnings or errors. These counters do not establish a repeated user send. |
| `retained`, `successful_writes`, `matched` | Parsed page writes, successful writes and writes paired with a read. Pairing uses the request ID and process when available, within 180 seconds. Check `ambiguous_reads` and `unparsed`. Reused IDs and missing logs can affect matching. |
| `slow_pages`, `slow_small_pages` | Matched pages taking at least 2 seconds from read completion to write completion, and the subset up to 64 KiB on the wire. These thresholds help compare workloads. |
| `max_after_read_ms`, `max_before_prepare_ms` | Longest matched interval and longest estimated time before preparation. The second subtracts [preparation and write times](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/remote_control/websocket.rs) on each individual page, skipping missing or negative estimates. `before_prepare_samples` gives the eligible count. That interval can include scheduling and queueing. It cannot isolate one queue or measure delivery or rendering. |

`wire_bytes` totals logged page payloads. The peaks `max_bytes`, `max_read_ms`, `max_prepare_ms` and `max_write_ms` may come from different requests. Avoid subtracting independent maxima.

### Check temporary storage before retrying an attachment

An account can reach a user quota while the filesystem still has free space. On the host, run the following as the account running Codex. Check the actual temporary directory separately if the service uses a different one.

```sh
python3 -IB space.py --directory /tmp
python3 -IB space.py --directory "$HOME" --min-mib 6144
```

`space.py` reads filesystem statistics and, on native x86-64 Linux with a compatible kernel, attempts a read-only [user quota query](https://man7.org/linux/man-pages/man2/quotactl.2.html). It does not allocate a test file, change quotas or clean directories. The estimate uses the smaller of available filesystem space and remaining user quota, counting a soft limit conservatively. A null quota means no usable limit was reported. Group limits, project quotas, permissions, other tasks and container policies can still prevent writes. `above_threshold` cannot guarantee a write will succeed.

Exit code 1 flags a low estimate or exhausted inodes, 2 means the directory could not be checked or the arguments were invalid. The default 512 MiB warning is adjustable. The second example checks the 6 GiB reserve used by the optional preview experiment. For large builds, use a private scratch directory on a suitable volume, verify the deliverables and remove only disposable files from that run. Avoid bulk deletion in shared temporary directories.

### Budget parallel builds on a separate work volume

Moving the checkout leaves tool downloads, imported assets, test copies and temporary files on their own configured paths. Inspect the actual destinations. A slow send can also come from a large history page occupying a connection. Removing pending messages will not recover build storage. Check for receipts before retrying a send.

Use an existing private directory on your work volume. Verify the intended device is mounted first. The commands below run on Linux. They need no network access or administrator privileges. Replace the example directory and the size estimates for your machine.

```sh
work=/path/to/private-directory
python3 -IB space.py --directory "$work" --separate-from "$HOME" \
  --peak-mib 4096 --concurrent-mib 2048 --min-mib 15360
python3 -IB scratch.py --root "$work" --peak-mib 4096 --min-mib 15360 --check
python3 -IB scratch.py --root "$work" --peak-mib 4096 --min-mib 15360 -- \
  sh -c 'printf "%s\n" "$WORK_SCRATCH"'
```

* `space.py` subtracts the additional writes you estimate for this job and other jobs. In this example the target needs 21 GiB free. The 15 GiB reserve is an example. Check both the system filesystem and the temporary directory if they are different. The new `--separate-from` option returns 1 on the same filesystem. A different device number alone cannot confirm the expected disk identity.
* `scratch.py` requires an absolute, owner-only directory (mode 0700), with no symlinks and a different filesystem from `$HOME` by default. Set `--separate-from /` if the system disk is the volume to avoid. Use one root for cooperating jobs and a filesystem with reliable local advisory locks. A short lock serializes admission. Each foreground command holds its own space claim until it exits. Other commands can proceed when enough room remains. Unlocked stale claims are ignored. The check counts outstanding estimates in full, which can be conservative after partial writes.
* Each command gets a fresh directory in `WORK_SCRATCH`, `TMPDIR`, `TMP` and `TEMP`. The working directory stays unchanged. Point the tool's own output and cache options there too. The command's exit status is preserved. A failed admission exits with 73 or 75 and never falls back to the system disk. The estimates do not enforce storage limits. Background descendants can outlive the claim. Output files stay available. Remove only your own finished, verified scratch data.
* Avoid copying full import caches, generated folders and version-control data into every test tree. Preserve symbolic links when they are needed. Keep active SQLite files, executable tools and permission-sensitive files on compatible local storage. Stagger bulk copies if disk wait increases.

For preview backups, keep the live database local and small. A host-specific deployment can move closed batches into private encrypted segments on another volume, verify each read-back and publish a recovery index before rotating the live file. Retain the prior database on failure and preserve a separate recovery key. The optional preview experiment in this repository uses its documented local backup format. The storage probes never change history, swap or quotas.

### Check for a backlog at the local proxy

Use this optional check on Linux when Codex explicitly connects to a proxy at `127.0.0.1`. It requires `ss` from iproute2. Replace 3322 with the actual local proxy port. Switch conversations or start a normal task while the command runs.

```sh
python3 -IB watch.py --port 3322 --watch-seconds 90 --by-minute
```

`watch.py` starts the two read-only probes together in the foreground. Keep `pressure.py` and `pages.py` next to it. It uses the Python standard library. The default is 90 seconds, with a range of 1 to 3,600. Optional `--pid` restricts the socket probe. Use `--by-minute` to align the two summaries by UTC minute.

Check each side's `status` before comparing `tcp.split_at_start` with `pages.slow_pages`, `pages.queue_disconnects` and `pages.ws_reader_disconnects`. A missing minute on one side appears as `null`. Page logs may have no events for a minute. Collection gaps are reported separately. Either probe can still return useful data when the other fails. Exit codes are 0 for complete coverage, 1 for partial coverage or no visible sockets, 2 for invalid arguments or two unavailable probes and 130 for interruption.

For a delay when switching conversations, start with `pages.slow_small_pages`. Compare `pages.max_before_prepare_ms` with `pages.max_read_ms`, `pages.max_prepare_ms` and `pages.max_write_ms`. A long interval before preparation can include scheduling and other work already in progress. Check `resume_events`, `notifications` and `model_retries` in the same UTC minute. These counters cover the host. A missing field may indicate an older probe. Run `pages.py` or `pressure.py` individually for their full reports.

With `--by-minute`, each UTC minute containing a slow page has a `slow_page_tcp_status`. The top-level `slow_page_tcp_minutes` counts **minutes** in each observed category. One minute may contain many slow pages.

| Status | What the socket samples show |
|---|---|
| `high_seen` | At least one sample reached the threshold. Other samples may be missing. |
| `no_high_with_visible_samples` | The TCP probe completed. Every sample in this minute saw a connection and stayed below the threshold. |
| `no_visible_sockets` | Sampling completed but saw no matching connections in this minute. |
| `no_tcp_samples` | There is no corresponding TCP minute. |
| `incomplete` | Sampling or visibility was incomplete, and no high sample was recorded. |

A watch can cover only part of a minute. Check `polls` and `visible_samples` and allow for spikes between samples. A shared minute cannot identify which connection carried a page or establish why a delay occurred.

`pressure.py` reads kernel TCP metadata about once a second for up to an hour. It makes no network requests, captures no payloads and changes no settings. It matches the process name `codex` and the chosen IPv4 loopback destination. To restrict the check to one process, add `--pid` followed by its process ID. The JSON omits socket addresses and process IDs.

Compare the same UTC minutes. Check `visible_samples` first. A zero count means the probe had no matching sockets to measure. Transparent routing, IPv6, a different executable name and restricted process visibility can all cause this. Exit code 1 means partial coverage or no visible sockets. Code 2 means the tool could not sample or the arguments were invalid.

- `peak_sendq_bytes` is the largest observed queue for one socket. `peak_total_sendq_bytes` sums queues at each sample and reports the largest simultaneous total.
- `high_samples` counts samples with at least one socket at or above 128 KiB. `multiple_high_samples` requires two or more. `longest_high_run` counts consecutive observations, which can involve different sockets. The threshold is a diagnostic convention, independent of the app's message queue capacity.
- If queues build while `pages.py` shows fast reads followed by long waits or disconnects, compare quiet periods with concurrent uploads. These aggregate samples cannot identify the mobile connection, attribute delay to a particular provider, or prove delivery. A clean sample can miss a brief spike.

#### Comparing connections across a change

Start this probe **before** an approved routing change. Substitute your local port.

```sh
python3 -IB pressure.py --port 3322 --watch-seconds 180 --split-at-start --by-minute
```

Under `split_at_start`, `at_start` tracks sockets visible in the first sample with usable identities, even if that set is empty. `first_seen_later` tracks sockets first observed after that sample. Each UTC minute uses the original baseline. `longest_same_socket_high_run` counts consecutive high samples on one socket. A missing sample breaks the run. Minute-level runs reset at each boundary.

The probe uses Linux socket cookies in memory and omits them from the report. With missing, invalid or duplicate identities, both groups skip the sample, `identity_error_samples` increases and the report is partial. Overall queue measurements remain available. Check the visibility and error counts of each group. A connection first seen later could have been open earlier. Neither group identifies a proxy route, client device or task.

A configuration reload can leave existing connections on the previous route. Check routing locally and let active work finish before drawing conclusions. Compare interleaved trials with small HTTPS requests on existing and new connections during synthetic uploads. Keep the endpoint and certificate checks unchanged. Verify byte counts, unrelated traffic, fallback and rollback. A separate pool can reduce competition, with some extra resource use. The link capacity still applies. This repository includes no proxy configuration or provider-specific setup.

### When reply text fills the queue

A healthy local picker can coexist with a failed mobile send. Version 0.180.0 uses a [bounded transport channel](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/mod.rs#L22) and can [disconnect a slow reader](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/transport.rs#L206-L214). The host counts include other connections. The per-second notification count cannot tell you how many slots were free on one connection. Splitting a large response into many short replies can add traffic.

**If you maintain an app-server client**, try a lower-traffic mode that displays a completed answer without streaming each fragment. Merge this into the existing [initialize capabilities](https://developers.openai.com/codex/app-server/) for a test connection. Preserve other capabilities and any existing exclusions.

```json
{"optOutNotificationMethods":["item/agentMessage/delta"]}
```

Handle `item/completed`, `turn/completed`, errors and approvals. Reconcile with paginated history after reconnecting. In three isolated runs per mode using managed 0.180.0, stdio and a simulated model, the same 528 text fragments produced 528 delta notifications by default and zero with this option. Each run kept one complete answer and matching history. The trade-off is no incremental text on that connection. This test did not measure mobile latency. A separate PC probe cannot set another client's preferences. Do not put this JSON in `config.toml`.

## Check the picker and project

`picker.py` sends concurrent requests over one local, user-owned Unix socket, with an eight-second total deadline. It checks remote status, models, configuration, collaboration modes and provider capabilities. It accepts a user-owned link to a user-owned socket. The daemon may use cached data or contact the configured provider. The probe never starts generation or forces a refresh.

- `connected` and `model/list` with `ok` show that the host can return a list. Check first-page `count`, `defaults` and `more`. If the picker still spins, reopen it and compare with a second client. The host cannot see the tablet display.
- For `empty`, `error` or `timeout` compare individual calls. Check workspace, version compatibility and connectivity. For `missing_socket` or `unavailable` check the user, default home, server and aiohttp. Exit codes are 0 for healthy, 1 for abnormal or incomplete and 2 for a missing socket or invalid directory. Preserve active tasks.

### Optional live media settings for one or all projects

On managed Codex 0.180.0 this development feature omits media from some live notifications, including uploads. **The client can show blank images.** Keep working links to original files. Text bursts, network failures and slow model responses can still cause delays. You can test this without changing history storage.

Choose one [configuration level](https://developers.openai.com/codex/config-basic/). Use `.codex/config.toml` inside a trusted project for a trial or `~/.codex/config.toml` for the user's default across projects. Merge only this key into the existing section. Avoid a second `[features]` header or conflicting project overrides. Keep personal settings out of shared projects.

```toml
[features]
omit_app_server_notification_media = true
```

```sh
.venv/bin/python -IB picker.py --all-projects
.venv/bin/python -IB picker.py --project /path/to/project
```

The optional audit reads distinct working directories for non-archived paginated threads in the local `state_5.sqlite`. It checks the default and up to 256 directories, one config request at a time on the same socket within the probe deadline. Only use it with a trusted index and local directories. Output contains counts, never paths or configuration contents.

- `project_media.status=ok` requires a true default and a true flag for every indexed directory. `mixed_or_off` means at least one setting was false or unset. Check one directory with `--project` to see its effective value.
- Missing directories, no matches, errors or a truncated scan are incomplete. A timeout can leave partial counts. These cases and mixed settings return exit code 1. An unavailable index returns 2. Neither the audit nor a single `config/read` can verify an already loaded conversation.

In an isolated test with a synthetic PNG and a local model simulator, [notification filtering](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/notification_media.rs) reduced a serialized input notification from 1,429,744 to 472 bytes and a generated result from 1,429,622 to 418 bytes. History still returned the full test image with cache conversion off. These are individual payload sizes. Check a new conversation, image display, file links and disconnect counts under similar loads.

In this test, reloading config left already loaded conversations on their old value. New conversations and a previously unloaded conversation used the new value. Merely switching tabs may reuse a loaded conversation. Let active work finish. To undo the change, restore the original key or remove only the added key, then check a new conversation.

## Privacy and reporting

Diagnostics return aggregate JSON. Receipt checks read private text locally in memory. The reports omit message bodies, titles, paths, original request IDs, model names and credentials. Timestamps and counts can still reveal activity. Review any report before sharing. Include the OS, managed server version, client type, time zone and how results change with concurrency. Keep raw logs, databases and screenshots private.

## What worked on the test host

Arch Linux x86-64, 16 GB class RAM, NVMe for local history, Python 3.14, aiohttp 3.14, NumPy 2.5, OpenCV 5.1, pngquant 3.0.3, iOS/iPadOS remote use. The CLI was 0.179.0 while the managed server was 0.180.0. Check the server version independently.

1. Keep long reusable scripts on the host. Pass short parameters. Capture bulky output locally and return the relevant lines, including failure context. Avoid embedding binary data in commands.
2. Keep full-resolution files accessible through a supported attachment mechanism. Test a direct host path only with a trusted client that can open it. Avoid publishing private files to solve a broken preview.
3. Use native deferred loading when the client supports it. See the [app-server protocol](https://developers.openai.com/codex/app-server/). A host probe cannot enable a client control.
4. Separate bulk transfers from interactive work when possible. Compare the same workload before changing network settings. Avoid reconnect loops.

In a network-isolated copy, 20 concurrent history requests including seven image lookups returned 35.89 MB of serialized JSON before previews and 5.86 MB after. Some windows overlap. The response digests matched the baseline after restoration. This measures one image-heavy workload. It cannot predict mobile speed or the throughput of 20 simultaneous model jobs.

An optional task instruction can reduce streamed text during parallel work.

> During parallel work, summarize results and decisions here. Put long tables, logs and large code listings in files and link to the readable originals. Save screenshots as files and open them directly instead of printing their encoded contents. Include full details here when I request them.

### Heavy CPU contention

On a busy Linux host, compare CPU pressure, local probe latency and network queues. The test host used a modest normal-scheduler priority boost for the verified app-server threads only, with [reset-on-fork](https://man7.org/linux/man-pages/man7/sched.7.html) so spawned builds kept their normal priority. This requires host-specific process checks. These scripts do not change scheduler policy. A fast local probe cannot confirm delivery to a tablet.

## Reduce bursts from commands and screenshots

Use [output.py](output.py) on a Linux host with Python 3.11+ and Bash. It needs only the standard library. It reads standard input and writes standard output. It saves no log, changes no setting and affects only commands you pipe to it. Run these examples from this repository.

```bash
python3 -IB test_output.py
set -o pipefail
# Replace the producer on the left with a noninteractive command.
python3 -c 'for i in range(3000): print("line", i)' 2>&1 | python3 -IB output.py --summary
```

- With `--summary`, the filter drains input through the end and emits the result once. Up to 8 KiB passes unchanged. Above that it shows up to 2 KiB from the start and 4 KiB from the end plus an omitted-byte count. A failure in the middle can be hidden. Check the exit code and keep the original when needed.
- Without the flag, the filter forwards every byte in batches up to 8 KiB or about 250 ms, holding an incomplete UTF-8 character between batches. The first full buffer may wait until 180 ms from startup. Short input flushes at EOF. A client preview may still skip or truncate output.
- `pipefail` propagates a producer failure when the filter succeeds. Avoid these pipelines for interactive programs, required live progress, binary data, sensitive output, commands that need separate error streams or commands that change shell state. The filter does **no redaction**.

If the full log matters, run the command **once**, save non-sensitive output privately and summarize that file. This example leaves a new log for you to inspect and remove. Review it before sharing.

```bash
(
  umask 077
  log=$(mktemp "${TMPDIR:-/tmp}/command.XXXXXXXX") || exit 1
  rc=0
  python3 -c 'for i in range(3000): print("line", i)' >"$log" 2>&1 || rc=$?
  printf 'File %s, command exit %s\n' "$log" "$rc"
  python3 -IB output.py --summary <"$log" || exit 1
  exit "$rc"
)
```

For screenshots, save the file directly and use the client's local image viewer when available. Return a path and short diagnostics. Avoid passing Base64 through command output or command arguments. A path is useful only where the file is accessible. Use supported attachments for clients without host file access.

In a network-isolated test with managed app-server 0.180.0, a local mock model ran a command during a turn. The producer wrote 730 small lines (53,290 bytes) over roughly a second and exited with code 17. The mock relay delayed acknowledgements by 750 ms. All five unfiltered trials logged a queue-full disconnect. All five batched trials completed with seven output events and identical bytes. All five summary trials completed with one event. Both filtered variants preserved exit code 17. The simpler standalone command interface did not reproduce the same disconnect in the control test.

These are observations from one workload. The included tests cover the filter. The mock relay is separate. It cannot batch model text, change the remote client or prevent a network outage. To stop using it, remove the pipeline and any optional instructions you added.

## Optional experiment for large command pages

A completed command can contain its script twice, in the command itself and in a best-effort `unknown` action in the [app-server history](https://developers.openai.com/codex/app-server/). For new work, prefer file edits and short invocations. For existing history, `actions.py status` estimates the bytes spent on redundant actions. It checks all projects and only reads local files. The totals represent candidate item JSON, not measured network traffic.

**Risk of data loss.** Apply and restore write to an undocumented SQLite projection. Try them on an isolated copy with a consistent independent backup first. Use the ordinary local user, a trusted checkout and managed 0.180.0 with the exact tested schema, WAL storage and at least 6 GiB free. Keep `actions.py` and `preview.py` together. Stop other preview writers for the operation. No image encoder is needed. Restore before upgrading.

- This one-shot operation skips archived, legacy, missing and busy conversations. It requires a regular local session file, a completed turn, a successful Bash command, and exactly one derived `unknown` action matching the long script. Scripts must have at least 8,192 characters. Records over 768 KiB are excluded.
- Only that redundant action list becomes empty. Some clients may display fewer action labels. The full command, output, exit code, conversation text, original session file, order and pagination keys stay intact. No commands are executed. An isolated simulated turn reduced one history response from 143,407 to 72,351 bytes. Cold reads, continuation and byte-exact restoration passed. Tablet rendering remains unverified.

```sh
.venv/bin/python -IB actions.py status
# Isolated copy only for the first round trip. Pick a new batch name each time.
.venv/bin/python -IB actions.py apply --batch check1 --allow-cache-write
.venv/bin/python -IB actions.py verify --batch check1
.venv/bin/python -IB actions.py restore --batch check1 --allow-cache-write
.venv/bin/python -IB actions.py verify --batch check1
```

Keep the private undo index at `~/.local/state/codex-remote-tuning/actions-check1.json` and the tested code. The index stores internal row keys and digests without scripts or outputs. The tool validates reconstruction from the preserved command before changing a row, saves the index first, and skips diverging records. This index cannot recover a deleted command or replace a full backup. Verification reports `packed` for entries that can be reconstructed and `original` for unchanged or restored entries. No candidates means no new index. Exit codes 3, 4 and 78 indicate a competing writer, skipped entries and a guard failure. Recheck the batch after interruptions. Never publish the index or any database.

## Optional experimental PNG previews

**Risk of data loss.** This modifies an undocumented SQLite history projection. Use only on a disposable copy first, with an independent consistent backup. No automatic install. Default status mode is read-only. Do not run alongside a different history writer or another preview installation. The tool refuses root. Only Linux inotify, local WAL storage, managed versions 0.179.0 and 0.180.0 with the exact tested schema are supported. Unknown upgrades can block both conversion and restoration. Restore before upgrading. Never disable version or schema checks just to make it run.

By default, eligible unarchived paginated mobile-origin chats use inline previews for completed generated PNGs of 512 KiB to 12 MiB that pass file and quality checks. The original file must equal the saved data. The long edge is capped at 640 pixels. The script leaves original files and session logs alone. **Saving from chat on either device may save a smaller, palette-reduced image.** Backups under ~/.local/state/codex-remote-tuning include private PNG bytes and identifiers, survive chat deletion and are not encrypted by this tool. Review retention separately. Conversion stops near 4 GiB backup size or below 6 GiB free.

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

Expect 25 synthetic tests, no skips. Without the encoder variables the preview suite skips. Use an isolated test account or VM with a compatible copy, no real credentials and the same absolute paths as the original host. Never overwrite a live database to create a fixture. Verify that original PNGs, dimensions, transparency, recent pages and restoration work there before deciding whether to deploy.

In foreground `watch` mode, a backup write blocked by the 6 GiB free-space check pauses conversion. During the pause the watcher checks free space once a minute. On recovery it checks the managed version, reinstalls file watches and rescans eligible images. Completed previews and originals remain in place. A one-off `apply` still stops on low space. A projected recovery database size over 4 GiB or a failed compatibility check stops the watcher for review. The size estimate adds the incoming PNG size to the main database file size. Allow extra room for SQLite pages and the write-ahead log.

```sh
# One pass, then verify and restore before testing the foreground watcher.
.venv/bin/python -IB preview.py apply --allow-cache-write
.venv/bin/python -IB preview.py status
.venv/bin/python -IB preview.py restore --allow-cache-write
# Optional foreground mode. Stop with Ctrl+C before restoring.
.venv/bin/python -IB preview.py watch --allow-cache-write
```

To include conversations created locally and opened later on a paired device, first compare `preview.py status` and `preview.py status --all-projects`. This option widens the client filter across projects. It keeps the archive, pagination, local session file, version, schema, original image and storage guards on writes. Status counts candidates before final file checks. For the wider scope, add `--all-projects` to **each** `apply` or `watch` invocation alongside `--allow-cache-write`. Changing live notifications does not enable this cache option. Restore always checks all backed-up entries, so omit the scope flag on restore.

Stopping the watcher leaves previews in place. Run restore separately. It verifies the backup and only replaces entries still matching the preview digest. Changed or deleted rows are skipped. Exit 3 indicates lock contention, 4 skipped restoration entries, 5 busy one-pass work and 78 a guard failure. Keep backups until verified. The watcher groups ready events by thread and retries late writes with bounded delays. It does not intercept network traffic.

## Regional and platform limits

The code contains no country-specific server, IP address, DNS service, package mirror or hardcoded time zone. Use approved package sources and existing authorized access in your region. Service availability, supported clients, organizational policies and network conditions vary. No regional bypass is provided. Windows, macOS, Android hosts, custom storage layouts and network filesystems have not been validated. The mobile device itself needs no Python installation.
