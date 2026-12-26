# Codex 远程并发优化

[English](README.md) · **简体中文**

非官方工具。手机能看消息、模型选择器却在转圈，和大图拖慢整条远程连接，可能是不同问题。先查主机接口和历史分页，再判断是否需要预览工具。所有脚本都在电脑上运行，手机无需安装 Python。

## 三分钟开始检查

使用运行 Codex 的普通 Linux 用户，准备 Git、Python 3.11 以上、venv 和支持 JSON 的 SQLite。请使用本地 Linux 文件系统。诊断工具默认读取当前用户的 ~/.codex，不需要管理员权限。

```sh
git clone https://github.com/Nokia-fan/codex-remote-tuning.git
cd codex-remote-tuning
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -IB test_diagnostics.py
.venv/bin/python -IB picker.py
.venv/bin/python -IB pages.py
```

前四项诊断测试使用模拟服务，不需要真实账号。实际检查要求主机已完成配对并运行本地服务。分别在正常时和故障时运行最后两条，比较输出。不要连接不可信的套接字。

| 观察结果 | 怎么判断 |
|---|---|
| picker.py | 单次连接本地 Unix 套接字，同时检查远程状态、模型、配置、协作模式和提供方能力。总时限 8 秒，保留先完成的结果。不会提交模型任务或强制刷新。主机可能使用缓存或联系已配置的服务。 |
| connected 且 model/list 为 ok | count 为首屏可见模型数，defaults 为默认项数，more 表示还有下一页。若仍转圈，重新打开选择器，对照另一台客户端。主机正常无法证明平板已显示。 |
| empty、error 或 timeout | 对照各接口，检查工作区、版本兼容和连接。部分实验接口可能不存在。切勿只凭一次超时重启正在工作的主机。 |
| missing_socket 或 unavailable | 核对用户目录、服务、系统和 aiohttp。退出码 0 为通过，1 为异常或结果不完整，2 为找不到套接字。 |
| pages.py | 只读查询 logs_2.sqlite，汇总近 15 分钟尚未滚掉的记录。retained 是保留的分页写入数，matched 是能配对读写的数量。没有样本不代表没有故障。 |
| max_after_read_ms | 从读完到写完，含准备和排队。max_write_ms 是最长写入时间，两项峰值可能来自不同请求。请求编号可能复用。写完不代表手机收到或已渲染。 |

工具仅输出汇总 JSON，不打印账号、原始请求编号、真实路径、模型名或聊天内容。没有统计上报、常驻轮询、开放端口或代理改动。反馈问题时提供系统、主机服务版本、客户端类型、时区、汇总指标和单任务与多任务的差异。不要上传原始日志、数据库或凭证。

## 实测环境与策略

Arch Linux x86-64，约 16 GB 内存，NVMe 保存会话，Python 3.14、aiohttp 3.14、NumPy 2.5、OpenCV 5.1、pngquant 3.0.3，移动端为 iOS/iPadOS。命令行版本 0.179.0 时托管服务已是 0.180.0，要分别核实。

- 把大段脚本放在电脑上复用，调用时只传短参数。长日志先本地筛选，保留关键输出和报错上下文，避免把二进制编码反复写到命令中。
- 使用受支持的附件入口交付原图。受信任的客户端能打开本机路径时，可以附可点击的原文件直链。不要为了修复预览把私人文件公开。
- 客户端支持时优先使用[原生按需读取](https://developers.openai.com/codex/app-server/)。主机诊断脚本无法控制手机界面。尽量错开批量传输和交互操作，避免连续重连。
- 一次断网副本测试并发请求 20 页，含 7 张图片的定位读取，结果 JSON 从 35.89 MB 降至 5.86 MB。部分样本重叠，恢复后逐页摘要一致。该数据反映特定工作负载下的体积变化，不能换算手机提速比例或 20 个模型任务的吞吐量。

## 实验性图片预览

**此功能会改写内部 SQLite 分页缓存，有数据损坏风险。先做独立一致备份，在隔离副本验证。** 默认只查状态。不要与其他缓存修改工具同时运行。仅支持普通用户、Linux inotify、本地 WAL 数据库、托管包 0.179.0 或 0.180.0 及完全匹配的表结构。升级前先恢复，未知版本可能阻止写入和恢复。不要强行绕过保护。

仅处理移动端发起、未归档、采用分页历史的会话。检查已完成的 512 KiB 到 12 MiB 生成 PNG，核对原文件和内容一致后，将内嵌图替换为长边最多 640 像素的预览。保留原文件和会话日志。**手机与电脑从聊天另存都可能拿到降色缩略图。** 私有备份位于 ~/.local/state/codex-remote-tuning，含原图和内部定位信息，程序不额外加密，删除聊天后仍保留。备份接近 4 GiB 或余量不足 6 GiB 时暂停转换。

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

需通过 16 项合成测试，缺少编码器配置时会跳过。再到隔离虚拟机或测试账户，使用兼容副本，保持原有绝对路径，勿复制登录凭证。不要将副本覆盖到在用环境。核对图片、透明度、分页和回退效果。

```sh
.venv/bin/python -IB preview.py apply --allow-cache-write
.venv/bin/python -IB preview.py status
.venv/bin/python -IB preview.py restore --allow-cache-write
# 确认还原成功后，按需前台运行
.venv/bin/python -IB preview.py watch --allow-cache-write
```

同批就绪事件按会话合并，迟到或繁忙时有限重试。Ctrl+C 只停止监听，恢复需单独运行 restore。恢复时核对摘要，跳过已变更或删除的记录。退出码 3 表示锁冲突，4 表示恢复有跳过项，5 表示单次处理时数据库忙，78 表示保护检查未通过。验证前保留备份。

## 不同国家和系统

没有内置特定国家的节点、地址、DNS、镜像源或固定时区。请使用当地允许的依赖来源、账号和网络。服务可用性、工作区政策和移动客户端版本因地区而异。本项目不提供地区限制绕过功能。未验证 Windows、macOS、Android 主机、自定义存储目录及网络文件系统。
