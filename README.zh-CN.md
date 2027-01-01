# Codex 远程并发优化

[English](README.md) · **简体中文**

平板显示连接失效时，电脑仍可能显示 `connected`。这套非官方工具分别检查模型选择器、历史分页、断开告警和消息是否已到电脑。也可以合并命令输出，减少通知数量。所有脚本运行在已配对的 Linux 主机，手机和平板无需安装软件。

**发送超时后，先核对对话和待发消息。** 发布、部署和改文件等操作要避免重复执行。诊断脚本不会发送、重试或删除消息，也不会安装服务、开放端口、登录、修改代理或上报数据。文末的命令和图片缓存实验涉及写入风险。

## 三分钟开始检查

使用运行 Codex 的普通用户，准备本地文件系统、Git、Python 3.11 以上、venv 和 SQLite。实机检查使用受信任的默认 `~/.codex` 目录，无需管理员权限。测试使用临时模拟数据，无需 Codex 账号。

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

只查日志可直接运行 `python3 -IB pages.py`。`receipts.py` 单查历史也只需标准库。查模型和待发队列需要 aiohttp。分别在正常和卡顿时检查，尽量用相同任务对比单对话和多任务运行。

| 现象 | 优先检查 |
|---|---|
| 发送超时、任务似乎没开始 | 用 `receipts.py` 查已记录和待发输入，再确认实际操作结果。 |
| 切对话卡住、连接失效 | 操作前先运行 `pages.py --watch-seconds 180 --by-minute`，检查慢小页和队列满断开。 |
| 能看对话，模型选择却一直转圈 | 用 `picker.py` 比较读取模型和配置的耗时。 |
| 图片空白或很慢 | 先打开可信的原文件链接，核对下文项目设置，再决定是否需要预览转换。 |

分页测试包含一项纯内存压力测试。模拟 8 个进程复用请求编号、12 万条通知和 5 次队列满断开，核对 300 次增量读取与一次性汇总的结果是否一致，包括跨分钟统计。这项测试只验证计数准确性，不调用模型，不连接网络，也无法预测手机速度。

## 不知道哪个对话卡住时怎么查

卡顿后尽早运行 `python3 -IB thread_load.py --minutes 30`。按主机日志中的恢复请求次数选出最多六个候选，名额大于一时也保留最近一条符合条件的请求。可用 `--limit 12` 扩大范围。最多核对 256 组，排除已归档或没有分页历史的对话。输出不含编号、路径、标题或正文。依赖在 0.180.0 上验证过的内部表结构，`octet_length` 需要 SQLite 3.43 或更新版本。

每个候选最多取最新 25,000 条，按倒序每 100 条一组。`first_bytes` 和 `largest_bytes` 分别统计首组、最大组的 JSON 存储字节数，并指出最大组的主要内容类型。实际客户端会选择游标、按轮次取数或延后加载图片，传输分帧也有开销。后台自动恢复同样会计数，次数多、查不到记录都无法直接确定发送或加载失败。

留取故障时段的统计后，加 `--probe` 可通过主机现有 Unix 套接字逐个只读检查近期一页，要求延后取图。这个选项需要 aiohttp。页面仅在内存中处理，会增加少量本机读取并可能加快诊断日志轮转。不会执行恢复对话、启动任务、重发消息等操作。主机读取成功不能证明平板已经收到或显示。历史不可用或探测失败时退出码为 1。空页单独标明。

## 消息有没有到电脑

以下任一回执命令加上 `--summary` 即可查看中文摘要，默认输出仍为 JSON。输入顺序和退出码不变。多条历史匹配时，时间差只对应最新一条。未知时间差与 0 毫秒分开显示。

不记得原话时，可先检查项目当前的待发输入。把路径换成该对话在电脑上的准确工作目录。

```sh
python3 -IB receipts.py --project /path/to/project --pending
```

默认只读未归档分页对话的本机 SQLite 元数据，不查询消息正文，无需网络、后台服务或额外的 Python 模块。`pending_inputs` 和 `threads_with_pending` 分别统计待发条目数和涉及的对话数。`oldest_pending_ms` 是最早一条等待的毫秒数，空队列或时间异常时为 `null`。另三项按所在对话最近一轮的记录区分运行中、已结束或状态未知。运行中不能证明已处理这条输入。没有待发项也不能证明消息已到。多份数据库读取之间状态可能变化。

`--pending` 检查这个目录当前的全部待发输入，可选 `--project` 或 `--all-projects`，也可加 `--summary`，不能同时指定 `--queue` 或 `--minutes`。退出码 1 表示信息不完整，2 表示未匹配到项目、所需数据库不可用或参数无效。未知状态不能按零条处理。要确定某一条消息是否送达，请继续用下面的方式匹配，避免直接重发。

多个项目反复发送超时，可在主机直接检查所有项目。第二条显式允许在内存中读取并比对输入内容。

```sh
python3 -IB receipts.py --pending --all-projects --summary
python3 -IB receipts.py --pending --all-projects --compare-saved --summary
```

`--compare-saved` 仅在同一对话内将带文字的完整输入与最近一小时的已保存消息比对。`saved_overlap` 分别统计已有匹配、匹配多条历史、匹配到不同客户端消息编号的待发项数，三类可以重叠。相同内容可能是有意发送的。重试前请核对实际执行结果。检查不会发送、取消或自动去重。

内容比对按托管版 0.180.0 的本机库结构验证。最多比对 40 条待发输入，每个相关对话最多 128 条近期历史，单条上限 256 KiB，解析的 JSON 合计上限 8 MiB。结构不支持、待发项只有图片、检测到快照变化或超限时，结果可能为部分完成，`saved_overlap` 为 `null`。未知或零匹配不能证明消息是否送达。草稿可能还留在设备端。

把 `/path/to/project` 换成该对话在电脑上的准确工作目录。下面两条命令**任选一条**。第一条运行后，输入消息中有辨识度的一行文字。第二条先输入完整对话标题，再输入那行文字。直接在终端提示时输入，避免把内容写进命令历史。无法隐藏输入时会停止。请勿输入密钥或口令。

```sh
.venv/bin/python -IB receipts.py --project /path/to/project --minutes 30
.venv/bin/python -IB receipts.py --project /path/to/project --minutes 30 --queue
```

- `recorded` 统计指定目录、近 1 至 1440 分钟内，未归档分页对话中匹配的用户消息数。按单个文字片段区分大小写查找。为零时先核对路径、时间范围、格式和写入延迟。有记录说明主机已保存输入，操作是否完成仍需另查。
- `latest` 描述最新一条匹配。`later_reply_ms` 和 `later_command_ms` 是同一轮后续回复及命令的间隔。同一轮可能有多条输入。`creation_to_first_input_ms` 只对最早保留的用户输入显示，可能包括打字时间。以上均无法确认手机何时看到结果。
- `--queue` 要求该目录内标题或名称唯一。初始化后只调用本机[待发队列查询](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-protocol/src/protocol/common.rs)，最多 4 页，每页 10 条，总时限 5 秒，单条 WebSocket 消息上限 4 MiB。`pending_matches` 统计当前匹配的待发输入，不受历史时窗限制。有匹配时先等候。
- `same_input_different_id` 统计与已记录输入的全部内容完全相同，但客户端消息编号不同的待发项。重复可能出于用户本意。两次读取之间队列和历史也会变化。工具不会自动处理。
- `queue` 为 `checked` 时才会给出待发数量。`not_checked` 表示未查，`unavailable` 表示未能完成。套接字缺失、重名、分页异常或查询不完整都不能当作空队列。退出码 0 表示检查完成，1 表示部分完成，2 表示输入无效、找不到目标或历史不可读。

## 卡在什么地方

`pages.py` 只读 `logs_2.sqlite`，默认查看近 15 分钟仍保留的日志。按时间回查时，替换示例日期和时区偏移量。起点包含在内，终点不包含。按分钟输出统一用 UTC，只列有计数的分钟。

```sh
.venv/bin/python -IB pages.py --at 2026-01-15T14:20:00+05:30 --minutes 3 --by-minute
.venv/bin/python -IB pages.py --watch-seconds 180 --by-minute
```

回查允许 1 至 1440 分钟。日志滚动快时，可前台观察 1 至 3600 秒，每约 2 秒读一次新增记录，结束时输出一份 JSON，不自动保存文件。采样中按 Ctrl+C 返回部分结果。核对 `polls`、`poll_errors`、`log_resets` 和 `interrupted`。退出码 1 表示观察中断或采集不全，2 表示日志不可读或参数无效。两次轮询之间仍可能丢记录，零值和缺失分钟均不能排除故障。

| 指标 | 含义 |
|---|---|
| `queue_disconnects` | 明确记录的[发送队列满断开](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/transport.rs)，可能来自任一客户端。这条队列发送回复和通知，和待发用户消息分开统计。 |
| `transport_warnings`、`resume_events` | 远程 WebSocket 的非分页写入告警或错误、准备恢复运行中对话的次数。一个连接可能恢复多个对话。 |
| `ws_reader_disconnects`、`ws_writer_stops` | 读取端断开和写入端停止的告警数。一次断开可能同时记录两条，不能相加当成两次故障。 |
| `ws_close_frames`、`ws_idle_timeouts`、`ws_pong_timeouts` | 根据[托管版 0.180.0 的读取逻辑](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/remote_control/websocket.rs#L1206-L1298)，分别统计收到关闭帧、空闲超时和心跳应答超时。收到关闭帧不能说明对方为何关闭。 |
| `ws_connected`、`ws_recoveries`、`max_ws_recovery_ms` | 主机连接成功次数、配对的重连次数及最长间隔毫秒数。首次连接只计入成功次数。同一进程在一次读取端断开后 180 秒内再次连上才配对。缺少进程标识、配对有歧义、检测到日志重置时不跨段估算。重连耗时记在连接成功的那一分钟，移动端恢复可能更晚。 |
| `notifications`、`peak_notifications_per_second`、`text_deltas`、`command_deltas` | 全机日志里的[通知事件](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/outgoing_message.rs)总量、单个自然秒峰值、助手文字片段数和命令输出片段数。仅凭峰值无法确认受影响的设备或断开原因。 |
| `busiest_before_disconnect` | 选择断开前通知最多的一次，汇总它之前的 10 个完整自然秒，断开当秒另列。跨分钟也可统计。`span_seconds` 是时窗与查询范围重叠的秒数，无法保证日志完整。没有捕捉到断开时为 `null`。 |
| `catalog_warnings`、`model_retries` | 模型目录告警和模型请求重试告警。不能据此判断用户消息重复发送。 |
| `retained`、`successful_writes`、`matched` | 成功解析的分页写入、其中写入成功和能匹配读取的数量。按请求编号及可用的进程标识在 180 秒内配对。关注 `ambiguous_reads` 和 `unparsed`。编号复用与日志缺失可能影响结果。 |
| `slow_pages`、`slow_small_pages` | 配对记录中从读完到写完至少 2 秒的页数，以及其中传输量最多 64 KiB 的页数。阈值用于比较负载。 |
| `max_after_read_ms`、`max_before_prepare_ms` | 从读完到写完的最大间隔，以及准备发送前的最大估算耗时。后者逐条扣除同一页的[准备与写入时间](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/remote_control/websocket.rs)，跳过缺项和负值。有效样本数见 `before_prepare_samples`。其中可能包含调度和排队，不能定位特定队列，也无法测量移动端接收和显示。 |

`wire_bytes` 是日志中的分页传输总字节数。`max_bytes`、`max_read_ms`、`max_prepare_ms`、`max_write_ms` 可能来自不同请求，不要直接相减。

### 附件失败时先核对临时空间

即使文件系统显示有空闲空间，当前账户的配额也可能已经用完。请用运行 Codex 的普通用户在主机上检查。如果服务另设了临时目录，也要单独检查实际目录。

```sh
python3 -IB space.py --directory /tmp
python3 -IB space.py --directory "$HOME" --min-mib 6144
```

`space.py` 读取文件系统统计，在内核支持的原生 x86-64 Linux 上还会尝试[只读查询用户配额](https://man7.org/linux/man-pages/man2/quotactl.2.html)。它不创建测试文件，不改配额，不清理目录。可用空间估计取文件系统剩余量与用户剩余配额的较小值，软限制按保守值计算。配额返回空值，表示没读到可用的限制值。用户组、项目配额、权限、并发占用和容器策略仍可能阻止写入，`above_threshold` 不能保证写入成功。

退出码 1 表示空间不足或文件节点用尽，2 表示目录无法检查或参数无效。默认提醒线为 512 MiB，可以调整。第二条示例检查可选预览实验要求的 6 GiB 余量。大型构建请在合适的磁盘上新建私有工作目录，验证交付后只回收本次创建且确认可丢弃的文件。避免批量清空共享临时目录。

### 给并行任务分配工作盘空间

即使项目在工作盘，工具下载、导入缓存、测试副本和临时文件仍可能写入系统盘。先核实实际写入位置。远程发送慢也可能是大分页占用连接。清空待发消息无法回收构建空间，重试消息前先核对是否已经收到。

以下命令适用于 Linux，无需联网或管理员权限。先确认目标磁盘挂载正确，将示例路径换成该盘已经存在的私人目录，按本机调整预计用量。

```sh
work=/path/to/private-directory
python3 -IB space.py --directory "$work" --separate-from "$HOME" \
  --peak-mib 4096 --concurrent-mib 2048 --min-mib 15360
python3 -IB scratch.py --root "$work" --peak-mib 4096 --min-mib 15360 --check
python3 -IB scratch.py --root "$work" --peak-mib 4096 --min-mib 15360 -- \
  sh -c 'printf "%s\n" "$WORK_SCRATCH"'
```

* `space.py` 扣除本次和其他任务接下来还要写入的预计峰值。示例要预留 15 GiB，加上两个任务共需 21 GiB。系统盘与临时目录在不同文件系统时要分别查。指定 `--separate-from` 后，发现同一文件系统就返回 1。设备号不同仍需另行确认是否挂载了预期磁盘。
* `scratch.py` 需要绝对路径、仅本人可用的 0700 目录、无符号链接和可靠的本机文件锁。默认要求与主目录分盘。如果要避开系统盘，请传 `--separate-from /`。并行任务共用一个申请目录，仅在检查和登记时短暂互斥。只要余量足够即可同时执行。前台命令退出时释放申请，已解锁的残留登记不计入用量。按在跑任务申请的全额计算，部分数据已经写入时估算会偏保守。
* 每个命令有独立目录，写入 `WORK_SCRATCH`、`TMPDIR`、`TMP` 和 `TEMP`，当前目录保持不变。还要显式设置工具自己的输出和缓存路径。保留子命令退出码。申请失败返回 73 或 75，禁止回落到系统盘。估算不会强制限制写入。后台子进程可能比申请存续更久。输出文件保留，完成验证后只回收本次任务自己创建且不再需要的文件。
* 每份测试副本尽量排除导入缓存、生成目录和版本库，保留必要的符号链接。活动 SQLite、可执行程序和权限敏感的文件留在兼容的本机文件系统。磁盘等待升高时错开大批复制。

预览恢复库可采用小型本机活动库。按主机环境部署时，可将旧批次转成另一块盘上的私有加密分卷，逐卷回读验证并提交恢复索引后再切换活动库。失败时保留旧库，妥善另存恢复密钥。公开仓库的可选预览实验仍用下文说明的本机备份格式。两个空间工具都不会改动会话历史、交换空间或系统配额。

### 检查发往本机代理的数据是否积压

如果 Linux 上的 Codex 显式使用 `127.0.0.1` 代理，可选用这项检查。需要 iproute2 提供的 `ss`。把示例端口 3322 换成实际本机端口。运行期间照常切换对话或启动任务。

```sh
python3 -IB watch.py --port 3322 --watch-seconds 90 --by-minute
```

`watch.py` 在同一前台窗口并行启动两项只读检查。请把 `pressure.py` 和 `pages.py` 放在同一目录。Python 部分只用标准库。默认观察 90 秒，可选 1 到 3,600 秒。`--pid` 只限定要观察的进程连接。`--by-minute` 会按 UTC 分钟对齐两路结果。

先看两边的 `status`，再把 `tcp.split_at_start` 的积压情况与 `pages.slow_pages`、`pages.queue_disconnects`、`pages.ws_reader_disconnects` 对照。某一边没有对应分钟时显示 `null`，可能是该分钟没有相应日志事件。采集缺口会另行标明。一路失败时仍会保留另一路的可用结果。退出码 0 表示采集完整，1 表示采集不全或未见可测连接，2 表示参数有误或两路都不可用，130 表示观察中断。

切换对话卡顿时，先看 `pages.slow_small_pages`。比较准备前估算耗时 `pages.max_before_prepare_ms` 和读取、准备、写入各自的峰值 `pages.max_read_ms`、`pages.max_prepare_ms`、`pages.max_write_ms`。准备前的等待可能包含调度和处理其他请求的时间。再看同一 UTC 分钟的 `resume_events`、`notifications`、`model_retries`。这些计数覆盖整台主机。旧版探针可能缺少部分字段。需要完整报告时可以分别运行 `pages.py` 和 `pressure.py`。

加上 `--by-minute` 后，每个出现慢页的 UTC 分钟都有 `slow_page_tcp_status`。顶层 `slow_page_tcp_minutes` 按实际出现的类别统计**分钟数**。同一分钟可以有多页变慢。

| 状态 | 该分钟实际采样结果 |
|---|---|
| `high_seen` | 至少一次达到积压阈值，其他采样可能有缺口。 |
| `no_high_with_visible_samples` | TCP 采集完整，该分钟每次都能看到连接，均低于阈值。 |
| `no_visible_sockets` | 采集完整，该分钟看不到符合条件的连接。 |
| `no_tcp_samples` | 没有相应的 TCP 分钟记录。 |
| `incomplete` | 采集或连接可见性存在缺口，已有样本未记录到高积压。 |

观察可能只覆盖该分钟的一部分。请同时看采样次数 `polls` 和可见次数 `visible_samples`。两次采样之间的尖峰可能漏掉。事件落在同一分钟，仍无法判断是哪条连接传输了这页，也无法据此确定延迟原因。

`pressure.py` 每秒左右读取一次内核 TCP 统计，最长一小时。只匹配进程名 `codex` 和指定的 IPv4 回环目的端口，可用 `--pid` 加进程号进一步限定。脚本不发网络请求，不抓取传输内容，不改设置。输出不含地址和进程号。

按相同的 UTC 分钟对照两份结果。先看 `visible_samples`，为零表示没有可测的匹配连接。透明代理、IPv6、进程名不同或权限受限均可能导致这种情况。退出码 1 表示采集不全或没有可见连接，2 表示无法采样或参数有误。

- `peak_sendq_bytes` 是单连接发送队列峰值，`peak_total_sendq_bytes` 是同一采样时刻各连接队列之和的峰值。
- `high_samples` 统计至少一条连接积压达到 128 KiB 的采样次数，`multiple_high_samples` 要求同一时刻至少两条。连续达到阈值的最长采样次数为 `longest_high_run`，期间可能换过连接。128 KiB 是观察用的参考值，与应用层消息队列容量无关。
- 如果积压恰好伴随历史页读完后长时间等待或断开，比较空闲时和多路上传时的表现。统计无法识别哪条连接属于平板，也无法确定具体服务商的责任或消息是否送达。采样间隙仍可能错过短时尖峰。

#### 对比调整前后出现的连接

在获准调整分流**之前**开始采样，端口换成实际本机端口。

```sh
python3 -IB pressure.py --port 3322 --watch-seconds 180 --split-at-start --by-minute
```

查看 `split_at_start`。第一份连接标识完整的有效样本中可见的连接归入 `at_start`，即使该样本没有连接也会建立基线。以后才首次看到的连接归入 `first_seen_later`。各 UTC 分钟共用这条基线。`longest_same_socket_high_run` 统计同一条连接连续达到积压阈值的最长采样次数。漏采会中断连续计数，分钟桶内的连续计数从该分钟起算。

Linux 套接字标识只在内存中比较，不写入报告。标识缺失、无效或重复时，两组都跳过当次分组，`identity_error_samples` 增加，状态显示 `partial`。总体积压统计仍保留可读的数据。先看各组的可见样本和错误数。首次观察的时间可能晚于建立连接的时间，不能据此认定线路、设备或任务。

热加载后，已有长连接可能继续走原线路。先在本机核对实际分流，保留在跑的任务。用模拟数据并发上传，交替复测已有连接和新连接的小请求耗时。保持服务器和证书校验不变，核对上传字节、其他应用的分流、故障切换和回退。独立连接池有机会减少排队，也会增加资源占用，实际带宽仍有上限。本仓库不包含代理变更脚本和特定服务商配置。

### 回复文字也会占用发送队列

主机能返回模型列表时，移动端发送仍可能失败。0.180.0 使用[有容量上限的传输通道](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server-transport/src/transport/mod.rs#L22)，有可能[断开读取过慢的连接](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/transport.rs#L206-L214)。全机通知总量包含其他连接，不能根据每秒通知数推断某条连接还剩多少空间。刻意把长回复拆成密集短消息也可能增加流量。

**自行维护 app-server 客户端时**，可在测试连接中尝试等完整回复到达后再显示。把下列字段合并到[初始化参数](https://developers.openai.com/codex/app-server/)的 `initialize.params.capabilities` 中，保留其他能力和已有排除项。

```json
{"optOutNotificationMethods":["item/agentMessage/delta"]}
```

继续处理 `item/completed`、`turn/completed`、错误与审批，重连后用分页历史校对。托管版 0.180.0 在隔离环境通过 stdio 和模拟模型分别测试三次。相同的 528 段回复文字，默认每次收到 528 条增量通知，启用该选项后每次为 0。六次均保留一条完整回复和一致的历史。代价是这条连接不再逐段显示回复。没有测量平板耗时。电脑上另开的检查连接无法设置其他客户端的偏好。不要把这段 JSON 写入 `config.toml`。

## 检查模型和项目配置

`picker.py` 通过当前用户的本地 Unix 套接字并发检查远程状态、模型、配置、协作模式和提供方能力，总时限 8 秒。支持用户本人持有的符号链接指向本人持有的套接字。主机可能使用缓存或联系已配置的服务。检查不会生成内容或强制刷新。

- `connected` 且 `model/list` 为 `ok` 表示主机能返回列表。`count` 为首屏可见数量，`defaults` 为默认项数，`more` 表示还有下一页。若仍转圈，重新打开选择器，对照另一台客户端。主机检查无法看到平板界面。
- 若出现 `empty`、`error` 或 `timeout`，逐项比较耗时，检查工作区、版本和连接。`missing_socket` 或 `unavailable` 时核对用户、默认目录、主机服务和 aiohttp。退出码 0 为正常，1 为异常或结果不全，2 为缺少套接字或目录无效。保留运行中的任务。

### 按项目试用或设为所有项目的默认值

在托管版 Codex 0.180.0 上，以下开发选项会省略部分实时通知中的媒体数据，也影响上传图片。**客户端可能显示空白预览。** 请保留能打开的原文件链接。文字突发、网络中断和模型等待仍会造成延迟。可以单独试用这项设置，无需改动历史缓存。

选择一个[配置层级](https://developers.openai.com/codex/config-basic/)。单项目试用写入可信项目里的 `.codex/config.toml`，所有项目共用的默认值写入 `~/.codex/config.toml`。已有 `[features]` 时只合并下面的键，避免重复建节。检查项目内是否有冲突的覆盖值。个人设置不要提交到团队项目。

```toml
[features]
omit_app_server_notification_media = true
```

```sh
.venv/bin/python -IB picker.py --all-projects
.venv/bin/python -IB picker.py --project /path/to/project
```

全项目检查从本机 `state_5.sqlite` 读取未归档分页对话的工作目录，去重后检查默认值和至多 256 个目录。复用同一套接字，在探测时限内逐个读配置。仅用于可信索引和本地目录。只输出统计，不显示目录、配置正文或消息。

- `project_media.status=ok` 要求默认值和所查目录全部开启。`mixed_or_off` 表示有关闭或未设置的值。可用 `--project` 单查一个目录。
- 没有匹配目录、路径失效、读取失败或超出上限均标为不完整。超时时可能只拿到部分计数。这些情况和设置未全部启用时退出码为 1，索引不可用时为 2。两种检查都无法证明已加载的旧对话使用了新值。

托管版隔离测试使用合成 PNG 和本机模拟模型。启用[通知过滤](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/src/notification_media.rs)后，单条输入通知从 1,429,744 字节降至 472 字节，单条生成结果从 1,429,622 字节降至 418 字节。未启用缓存转换时，历史读取仍可取回完整测试图。这些数字只反映单条通知大小。请在新对话核对图片显示、原文件入口和相近负载下的断开次数。

实测重新读取配置后，已加载的对话沿用旧值。新对话和已卸载后重新加载的旧对话采用新值。仅切换标签页可能复用旧对话。让现有任务正常完成。撤销时恢复原值，或只去掉新增的键，再用新对话核验。

## 隐私与反馈

诊断脚本输出汇总 JSON。消息核对会在本机内存中读取私人文字。报告不包含聊天正文、标题、路径、原始请求编号、模型名或凭证。时间和计数仍可能反映活动规律，请审查后再分享。反馈时可提供系统、托管服务版本、客户端类型、时区以及单任务与多任务的差异。原始日志、数据库和屏幕截图请留在本机。

## 实测环境与策略

Arch Linux x86-64，约 16 GB 内存，NVMe 保存会话，Python 3.14、aiohttp 3.14、NumPy 2.5、OpenCV 5.1、pngquant 3.0.3，移动端为 iOS/iPadOS。命令行版本 0.179.0 时托管服务已是 0.180.0，要分别核实。

- 把大段脚本放在电脑上复用，调用时只传短参数。长日志先本地筛选，保留关键输出和报错上下文，避免把二进制编码反复写到命令中。
- 使用受支持的附件入口交付原图。受信任的客户端能打开本机路径时，可以附可点击的原文件直链。不要为了修复预览把私人文件公开。
- 客户端支持时优先使用[原生按需读取](https://developers.openai.com/codex/app-server/)。主机诊断脚本无法控制手机界面。尽量错开批量传输和交互操作，避免连续重连。
- 一次断网副本测试并发请求 20 页，含 7 张图片的定位读取，结果 JSON 从 35.89 MB 降至 5.86 MB。部分样本重叠，恢复后逐页摘要一致。该数据反映特定工作负载下的体积变化，不能换算手机提速比例或 20 个模型任务的吞吐量。

可按需在任务中加入这句要求，降低并发时的文字量。

> 并行工作时，在对话里概述结果和需要我决定的事项。长表格、日志和大段代码保存在文件中，检查文件可读并附上原文件链接。截图优先存文件并直接查看，避免通过命令输出搬运图片编码。若我要求完整内容，请完整提供。

### CPU 争用高时

Linux 主机繁忙时，对照 CPU 压力、主机接口响应和网络积压。测试主机在普通调度策略内单独提高已核实的服务端线程优先级，同时用 [reset-on-fork](https://man7.org/linux/man-pages/man7/sched.7.html) 让新启动的构建任务保持默认优先级。进程核验方式依赖主机部署，这套脚本不会更改系统调度。主机响应快也不能证明平板已收到消息。

## 减少命令和截图产生的瞬时流量

在 Linux 主机上用 Bash 和 Python 3.11 以上版本即可运行 [output.py](output.py)，只依赖标准库。脚本从标准输入读，向标准输出写，默认不留日志，不改配置。只影响明确接入管道的命令。在本仓库目录试运行以下示例。

```bash
python3 -IB test_output.py
set -o pipefail
# 左侧可替换成自己的非交互命令
python3 -c 'for i in range(3000): print("line", i)' 2>&1 | python3 -IB output.py --summary
```

- 加 `--summary` 会持续读到输入结束，再一次输出结果。8 KiB 以内保持原样，超出则最多保留开头 2 KiB 和末尾 4 KiB，并注明省略的字节数。中间的报错可能被省略，务必核对退出码，必要时留原文件。
- 去掉参数会原样转发全部字节，每批最多 8 KiB 或约 250 毫秒，遇到不完整的 UTF-8 字符会接到下一批。首个满缓冲区最早在启动约 180 毫秒后发出，短输出在输入结束时立即发出。移动端预览仍可能缺段或截短。
- 过滤器成功时，Bash 的 `pipefail` 可以保留前面命令的失败状态。不要用于交互、必须实时显示进度的程序、二进制、敏感内容、需要分离标准错误或依赖当前 Shell 状态的命令。脚本**不做脱敏**。

要保留完整长结果时，命令只运行一次，将非敏感输出写进权限受限的新文件，再从文件读取摘要。下例保留文件，核查后可自行删除。分享前先检查内容。

```bash
(
  umask 077
  log=$(mktemp "${TMPDIR:-/tmp}/command.XXXXXXXX") || exit 1
  rc=0
  python3 -c 'for i in range(3000): print("line", i)' >"$log" 2>&1 || rc=$?
  printf '文件 %s，命令退出码 %s\n' "$log" "$rc"
  python3 -IB output.py --summary <"$log" || exit 1
  exit "$rc"
)
```

截图直接存成文件，支持时用本机图片查看工具打开。命令只返回路径和必要诊断，避免通过命令输出和命令参数搬运 Base64。只有能访问该文件的客户端才可用主机路径，其他客户端请用受支持的附件方式。

隔离测试使用托管版 app-server 0.180.0，在模拟模型的一轮对话内执行命令。命令用约一秒输出 730 行短文本，共 53,290 字节，故意以 17 退出。模拟中继将确认延迟设为 750 毫秒。原始输出的 5 次测试均出现队列满断开。合并模式 5 次均完成，每次 7 条输出通知，内容逐字节一致。摘要模式 5 次均完成，每次 1 条通知。两种模式都保留了退出码 17。单独调用命令接口的对照实验没有复现相同断开。

结果只代表这组负载。仓库单元测试验证过滤器，未包含模拟中继。它无法合并模型回复、改变移动端行为或防止网络中断。停用时去掉管道和自行添加的对应指令即可。

## 实验性长命令去重

有些已完成命令会保存两份相同的脚本，一份在完整命令里，另一份在[分页历史](https://developers.openai.com/codex/app-server/)的 `unknown` 动作解析里。以后写大段内容优先使用文件编辑和短命令。对现有历史，可用 `actions.py status` 只读估算所有项目中重复动作的大小。统计口径为符合条件的记录 JSON，实际网络流量另测。

**写入和恢复都会修改内部 SQLite 分页缓存，有数据损坏风险。先用独立一致备份在隔离副本验证。** 使用普通用户、可信代码、托管版 0.180.0、完全匹配的表结构及本地 WAL 存储，保留至少 6 GiB 空间。`actions.py` 和 `preview.py` 放在同一目录。操作前停止其他预览写入，无需安装图片编码器。升级前先恢复。

- 仅手动单次运行。跳过归档、旧格式、缺少会话文件或有运行中任务的对话。要求原始会话文件正常、轮次已完成、Bash 命令成功，并且唯一的 `unknown` 动作与命令中的长脚本一致。脚本至少 8,192 个字符，记录最多 768 KiB。
- 只清空该条重复的动作解析列表，部分客户端可能少一个动作标签。完整命令、输出、退出码、聊天文字、会话原件、顺序及分页键保留。工具不会执行历史命令。隔离模拟中，一条分页响应从 143,407 字节降至 72,351 字节，冷加载、续接和逐字节恢复均通过。平板显示效果仍需实测。

```sh
.venv/bin/python -IB actions.py status
# 首次只在隔离副本验证，每次处理要用新的批次名
.venv/bin/python -IB actions.py apply --batch check1 --allow-cache-write
.venv/bin/python -IB actions.py verify --batch check1
.venv/bin/python -IB actions.py restore --batch check1 --allow-cache-write
.venv/bin/python -IB actions.py verify --batch check1
```

保留经过验证的程序和私有恢复清单 `~/.local/state/codex-remote-tuning/actions-check1.json`。清单只保存内部定位字段和摘要，不保存脚本和输出。写入前从保留的完整命令重建原记录并校验，先保存清单，再逐条比较，遇到变动就跳过。清单不能找回已删除的命令，也不能代替完整备份。`packed` 表示可按摘要重建，`original` 表示原样或已恢复。无候选时不会创建清单。退出码 3 表示写锁冲突，4 表示有跳过项，78 表示保护检查失败。中断后用原批次名复查。不要上传清单或数据库。

## 实验性图片预览

**此功能会改写内部 SQLite 分页缓存，有数据损坏风险。先做独立一致备份，在隔离副本验证。** 默认只查状态。不要与其他缓存修改工具同时运行。仅支持普通用户、Linux inotify、本地 WAL 数据库、托管包 0.179.0 或 0.180.0 及完全匹配的表结构。升级前先恢复，未知版本可能阻止写入和恢复。不要强行绕过保护。

默认处理移动端发起、未归档、采用分页历史的会话。检查已完成的 512 KiB 到 12 MiB 生成 PNG，核对原文件和内容一致后，将内嵌图替换为长边最多 640 像素的预览。保留原文件和会话日志。**手机与电脑从聊天另存都可能拿到降色缩略图。** 私有备份位于 ~/.local/state/codex-remote-tuning，含原图和内部定位信息，程序不额外加密，删除聊天后仍保留。备份接近 4 GiB 或余量不足 6 GiB 时暂停转换。

通过可信包管理器安装 pngquant 并独立核实来源，再复制为本人所有的常规文件，固定其摘要。每次打开新终端都需重新设置环境变量。请使用允许执行程序的磁盘。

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

需通过 25 项合成测试，缺少编码器配置时会跳过。再到隔离虚拟机或测试账户，使用兼容副本，保持原有绝对路径，勿复制登录凭证。不要将副本覆盖到在用环境。核对图片、透明度、分页和回退效果。

前台 `watch` 在保存备份前发现可用空间低于 6 GiB 时暂停转换。暂停期间每分钟只查一次磁盘余量。空间恢复后重新检查托管版本、安装文件监听并补查符合条件的图片。原图和已处理的预览保留。单次 `apply` 遇到空间不足仍会停止。恢复库主文件加待存 PNG 超过 4 GiB 或兼容性检查失败时，监听程序仍会退出，需人工复核。估算未包含 SQLite 页开销和预写日志，请额外预留空间。

```sh
.venv/bin/python -IB preview.py apply --allow-cache-write
.venv/bin/python -IB preview.py status
.venv/bin/python -IB preview.py restore --allow-cache-write
# 确认还原成功后，按需前台运行
.venv/bin/python -IB preview.py watch --allow-cache-write
```

要覆盖电脑上创建、后来用手机打开的对话，先比较 `preview.py status` 与 `preview.py status --all-projects`。该选项放宽所有项目的创建端限制。写入时仍检查未归档分页状态、本机会话文件、版本、库结构、原图和存储余量。状态显示的是最终文件检查前的候选数。采用此范围时，**每次**运行 `apply` 或 `watch` 都要同时传入 `--all-projects` 和 `--allow-cache-write`。实时通知设置不会自动启用缓存处理。`restore` 始终检查全部备份项，恢复时省略范围参数。

同批就绪事件按会话合并，迟到或繁忙时有限重试。Ctrl+C 只停止监听，恢复需单独运行 restore。恢复时核对摘要，跳过已变更或删除的记录。退出码 3 表示锁冲突，4 表示恢复有跳过项，5 表示单次处理时数据库忙，78 表示保护检查未通过。验证前保留备份。

## 不同国家和系统

没有内置特定国家的节点、地址、DNS、镜像源或固定时区。请使用当地允许的依赖来源、账号和网络。服务可用性、工作区政策和移动客户端版本因地区而异。本项目不提供地区限制绕过功能。未验证 Windows、macOS、Android 主机、自定义存储目录及网络文件系统。
