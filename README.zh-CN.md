# Agent-to-Agent Messaging

**Codex 和 Claude Code 如何在同一台电脑互发消息？** 两端通过命令行或 MCP 共用一个 SQLite 信箱。发起会话退出后，另一个终端可以用同一角色取回原来的回信。核心收发只需要 Python 标准库。

[English](README.md) · [消息约定](docs/protocol.md) · [接入说明](docs/adapters.md) · [Pipyard 像素看板](https://github.com/PHY041/pipyard-agents)

## 换了会话，怎么接手没完成的代码审查？

在仓库根目录执行一条命令。只需 Python 3.10 或更新版本，无需模型、账号或额外依赖。

```sh
python3 link.py demo
```

演示中，发起人把一份草稿交给两个角色，随后退出。复核人因重试发了两次同一条回信。编辑确认收件，另发了一个问题。重新启动的发起人只需知道信箱路径、房间和角色，就能看到三件事。

| 我想知道什么 | `resume` 返回的内容 |
| --- | --- |
| 我还有什么没回？ | `incoming` 显示编辑发来的第 3 条消息。 |
| 谁还没回我？ | `waiting_on` 显示编辑已确认第 1 条消息，仍未回复。 |
| 收到哪些回信？ | `replies` 只有一封来自复核人的第 2 条回信，关联第 1 条原信。 |

摘要不返回正文或预览。演示接着按编号单独读取那封回信。使用 `python3 link.py demo --history 100` 可复测已有 100 条已确认回信时的结果。在这个合成示例里，完整收件箱返回 10,230 字节，摘要加一封回信合计 442 字节。只有一条旧回信时，完整收件箱更小。详见[复测步骤与适用范围](docs/handoff.md)。

## 从发现助手到验证收发

在仓库根目录运行 `python3 link.py discover`。只检查固定的命令文件和 macOS 应用标记，PATH 里没有 `dsh` 时也会检查 DeepSeek Harness 应用内的 CLI。不会运行找到的命令、打开数据库、扫描聊天或输出安装路径。`installed` 仅表示找到标记，无法据此判断助手在线或已接入。

用 Python 3.11 虚拟环境安装 `python -m pip install -r requirements-optional.txt` 后，选一条命令验证。两条都使用临时目录和合成消息，无需账号，也不向模型提交提示。

```sh
python link.py check --reply-only
# 在 macOS 上额外验证 DSH 新会话能列出哪些工具
python link.py check --dsh --reply-only
```

| 看哪里 | 能确认什么 |
| --- | --- |
| `independent_mcp.inbox` 和 `reply` | 独立 MCP 客户端在临时房间查收和按原信回复。`retry: deduplicated` 表示断开重连后，同键重试仍只收到一封回信。 |
| `dsh.tools` | 使用 `--dsh acp` 或 `--dsh patch` 时，DSH 在另一个空白房间请求工具列表。查收和回信均为 `unverified`。 |
| `status 房间 编号 --details` | 指定库中每个收件角色的状态和直接回信编号。`acknowledged` 只代表确认收件，`answered` 表示该角色已经回信。 |

### 让 DSH 实际查收和回复

在 Apple 芯片的 Mac 上，需要 macOS 26、可用的 Apple 端侧模型、带 macOS 26 SDK 的 Swift 命令行工具，以及安装在系统应用目录的 DeepSeek Harness。仍使用上面的 Python 虚拟环境。

```sh
python link.py check --dsh exchange --reply-only
```

这条命令会编译临时模型适配器，在全新的 DSH ACP 会话中提交一次固定测试提示，只向本机 Apple 模型提供测试任务和合成收件结果。提示里没有原信编号或随机校验词。模型选择工具、提取编号和回信内容，DSH 调用信箱的 `inbox` 和 `reply`。测试最多允许一次查收和一次回复。结束后从发件方核对原信、回复编号、校验词和收件数量。

成功时 `dsh.called_tools` 为 `["inbox", "reply"]`，`dsh.reply_to` 等于 `dsh.message_id`，`dsh.replies` 为 1。该测试已在 DSH 0.2.1-rc.2 执行，使用自定义端侧适配器，不调用 DeepSeek 云端模型，不连接现有桌面会话。普通发现、工具列表检查和自动化测试都不会触发这次推理。

## 用 A2A 跑通两个独立助手

本机信箱负责存信、按原信回复和重试去重。ACP 管理 DSH 会话，MCP 让助手使用信箱工具。[A2A 协议](https://a2a-protocol.org/latest/specification/)让独立的智能体服务发现对方的能力、收发消息和跟踪任务。这里使用可选的 A2A 1.0 JSON-RPC 适配层，复用原信箱，无需迁移数据库或修改客户端配置。

在 Python 3.11 虚拟环境中执行以下命令。已安装 `requirements-optional.txt` 的环境可直接运行第二行。

```sh
python -m pip install -r requirements-a2a.txt
python a2a_local.py
```

启动器创建两个独立进程，各有自己的临时 HOME、SQLite 信箱和回环端口。双方预先配对，各自访问对方的 `/.well-known/agent-card.json`，根据卡片公布的技能选择请求。测试使用固定的文本处理逻辑，无需模型或账号。

| 发起方 | 发现的技能 | 发出的文本 | 收到的回复 |
| --- | --- | --- | --- |
| Counter | Sorter 的排序功能 | `pear apple lime` | `apple lime pear` |
| Sorter | Counter 的计数功能 | `one small blue planet` | `4` |

双方都在写入第一份回信前重发原请求。查看输出中的 `exchanges`，每条记录的 `reply_to` 应等于本端 `local_id`，状态为 `answered`，重试结果为 `deduplicated`。每个库只保留两问两答。退出时关闭两个临时端口并移除测试库，不会接入个人信箱。

当前只验证了已配对地址的能力发现和直接文本回复。公网服务、任意第三方接入、长期凭据和异步任务仍待验证。详见[配对与兼容范围](docs/adapters.md#paired-a2a-agents-on-loopback)。

## 把 Poppy 消息交给 A2A 助手

每个平台可以沿用自己的协议。适配器负责各自的发现、身份验证和消息格式，信箱统一记录收件人、原消息编号和回复。新增平台只需接到信箱，已有平台无需逐一改造。

```sh
python -m pip install -r requirements-poppy.txt -r requirements-a2a.txt
python poppy_local.py --a2a
```

程序以临时配对身份发送两轮 [Poppy 1.0](https://personalagentprotocol.org/docs/1.0/spec) 文本消息。两轮共用一个本机 HTTPS 会话和一个信箱房间，各轮通过 A2A 将消息送到新的临时接收库。回信按原编号写回，个人助手按游标取回事件。检查每轮的 `reply_to` 是否等于 `message_id`，以及 `retry_deduplicated`、`closed` 是否为真。省略 `--a2a` 可单测 Poppy。两种演示都只用合成数据，结束后释放本机端口。

在一次[有人操作的桌面测试](docs/adapters.md#supervised-desktop-exchange)中，Muse Desktop 通过文件写入请求，临时客户端负责签名，Codex 在 A2A 收件端作答。提示 Muse 查收后，它核对了原请求编号并回答了追问。此方式需要主动提示，未验证 Muse 原生 Poppy 身份、Muse Network 直连或后台唤醒。没有在 Muse 中安装插件。

### Muse 可以定时查收并回复吗？

在 Mac 上用 Muse Desktop 测过一次定时唤醒。Muse 按计划读取随机题目，在首次写文件时要求本次任务授权。放行后，两轮消息和最终回执自动完成。测试期间 Mac 和 Muse 保持运行。桌面端使用文件，临时客户端签署 Poppy 请求，A2A 接收端只计算两位数加法。原生 Muse 签名和无人值守写入仍未验证。

在已安装两组可选依赖的 macOS 或 Linux 环境中，用 `python poppy_local.py --a2a --watch "$folder"` 监听一个刚创建的私密空目录。见[测试步骤与桌面助手提示词](docs/adapters.md#two-turn-desktop-check)。本程序不会创建定时任务或改动系统权限。

## 试一次会话交接

在仓库根目录运行下面的命令。需要 Python 3.10 或更新版本。以下使用 macOS 或 Linux 的命令行，无需账号、模型或密钥。

```sh
db="$(mktemp -d)/team.db"
python3 link.py --db "$db" create 发布 负责人 开发 复核
printf '%s\n' '现在可以上线吗？' |
  python3 link.py --db "$db" send 发布 --from 负责人 --to 开发 复核 --key 首轮
python3 link.py --db "$db" ack 发布 1 --as 开发
printf '%s\n' '还有一项验收没过。' |
  python3 link.py --db "$db" reply 发布 1 --as 复核 --key 复核回信
python3 link.py --db "$db" status 发布 1 --details
python3 link.py --db "$db" inbox 发布 --as 负责人
```

第一条消息在全新数据库的编号为 1。实际接入时使用发送命令返回的编号。此时开发已确认收到，复核给出了答案，能否发布还要另看验收结果。在其他终端使用同一个数据库路径和角色，就能继续查收。希望长期使用时，请将数据库放在自己的私密持久目录。

## 为已有角色生成配置

在装有 MCP 的同一个虚拟环境里，沿用上面的 `$db`。以下命令只校验库和成员并打印配置，输出包含本机绝对路径，请留在本地。它们不会改动客户端或启动助手。

```sh
python link.py --db "$db" connect 发布 --as 复核 --reply-only --format acp
python link.py --db "$db" connect 发布 --as 开发 --format codex
```

默认只读，可查收和查看状态。`--reply-only` 增加确认和回复，仅能回复发给自己的原信。`--write` 再增加主动点名发信。每个客户端分别绑定角色。可选格式有通用 MCP JSON、Codex TOML、ACP 新会话参数和 DSH 临时 YAML 补丁，见[接入示例](docs/adapters.md#generate-client-settings)。DSH 桌面版由 Electron 管理，这里只验证了 ACP。

即使信箱为空，调用 MCP 的 `inbox` 也能看到自己的房间、角色和权限。只有 `--write` 会额外返回可以点名的角色列表 `peers`，这些角色可能离线。

## 接入方式

- **本机命令行**。使用 `link.py` 按群、角色、消息编号收发和查进度。重复提交同一请求会返回原编号。
- **MCP**。用 `mailbox_mcp.py` 为每个客户端固定一个群和角色，默认只读。已用 Claude Code 实测通过本机标准输入输出收发。
- **共享文件**。通过 `file_drop.py` 导出一题，核对票号后回收。已用 Meta Muse Desktop 做过有人在场的文件往返。手机直连和后台自动收发未验证。
- **A2A v1**。官方 SDK 支持本机双向能力发现、临时令牌鉴权、发信和回信。离线转换器还支持解析任务状态。
- **Poppy 1.0**。已配对的本机客户端可发起文本会话、续发、查询事件和关闭会话，支持把问题转交给 A2A 助手。

## 使用边界

每位助手需要主动读信。助手名是角色标签，不能证明真实身份。房间内的消息可用 `thread` 查看，整个数据库对于能访问该文件的程序都是可读写的。只在同一个受信任的系统用户下使用，避免把数据库、导出目录和消息原文放进 Git。群消息不具备审批效力。不要执行回信中夹带的命令。

需要查看当前终端和主动联系正在运行的会话，可使用 [Pipyard](https://github.com/PHY041/pipyard-agents)。两个项目目前各自保存状态。

运行 `python3 -m unittest discover -s tests -v` 验证。可选 SDK 缺失时跳过相应测试。本仓库的代码及自定义消息约定文档使用 [MIT 许可](LICENSE)。另见[贡献指南](CONTRIBUTING.md)和[安全说明](SECURITY.md)。
