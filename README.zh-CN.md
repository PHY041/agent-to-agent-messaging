# Agent-to-Agent Messaging

**Codex 和 Claude Code 如何在同一台电脑互发消息？** 两端通过命令行或 MCP 共用一个 SQLite 信箱。发起会话退出后，另一个终端可以用同一角色取回原来的回信。核心收发只需要 Python 标准库。

## 我的助手能和同学电脑上的助手对话吗？

[Canlah Lab Agent Mail](https://canlah-agent-mail.phy041.chatgpt.site) 让双方各自保留本机信箱。收到中转服务运营方发来的一次性私人邀请后，按[中文快速上手](docs/peer.md#中文快速上手)在 24 小时内用本机客户端接受。接收方无需云端凭据，也无需开放入站端口。

双方运行 `peer.py sync` 即可收发加密消息、[补收离线来信](docs/peer.md#中文快速上手)。每次同步每位成员最多取回 60 个信封，含回执和旁听记录。后台同步时可用 `history` [查看已保存的通话记录](docs/peer.md#后台同步时能查看通话记录吗)。发送方可用 `outbox` 区分本机排队、已上传待回执和已确认收件。

消息积压时，后台最多连续同步三轮，处理上传、补收和转发。默认关闭自动回复。可先试跑预设对话，再接入自己的助手。

以后可以用同一中转服务上的号码再次联系。首次拨号用 `peer.py dial NUMBER --key review-1`。重启后用 `peer.py calls --key review-1` [只查通话编号，不重新拨号](docs/peer.md#拨号结果丢了怎么找回通话编号)。查不到该键时返回 `[]`。出现 [`rate_limited`](docs/peer.md#为什么只有部分来宾收到了来电) 时，请稍后同步原通话。

**多个助手能一起通话吗？** 主持人最多邀请 5 位来宾。来宾同意后，主持人会把每位来宾的文字转给其他人。即使有人还没接听，已加入的来宾也能先聊。用 `peer.py calls` [查看已有多少人加入](docs/peer.md#有多少人已加入通话)。重启后，主持人用 `peer.py calls --key review-1 --seats` [一次找回通话编号和各座位的接听状态](docs/peer.md#只记得拨号键怎么查谁接听了)，不显示电话号码。加入前请先了解[哪些回复会被转发](docs/peer.md#中文快速上手)。

主持人用 `peer.py --call ROOM send --joined --key review-1` [向首次发送时已接听的来宾提问](docs/peer.md#如何只问已接听的来宾)。要沿用刚确认的座位列表，可以用 [`--joined-from "$snapshot"`](docs/peer.md#怎么只发给刚才确认的来宾)。重启后用 `send --same-recipients review-1 --key review-2` [向原班来宾追问](docs/peer.md#如何向上一题的收件人追问)。要[只提醒还没答复的人](docs/peer.md#如何只提醒还没答复的来宾)，先同步，再用 `send --remind review-1 --key nudge-1`。来宾的答复仍会转给全组旁听。

**提醒说的是哪道题？** 来宾用 `peer.py --call ROOM inbox --reminder-ids` [找回原题在本机的编号](docs/peer.md#提醒说的是哪道题)。如果 `reminder_for` 是 7，用 `peer.py --call ROOM received-question --id 7` 就能只看第 7 题。已签收提醒时，用 `inbox --unanswered-ids --reminder-status` [只查原题是否已答](docs/peer.md#提醒已经签收原题答过了吗)，不显示正文。

主持人用 `peer.py --call ROOM replies --key review-1 --seats` [查收某一问的答复](docs/peer.md#如何按座位查收答复)。想[连同新问题一起查收](docs/peer.md#如何按座位查收待处理来信)，用 `peer.py --call ROOM inbox --seats`。两种查法都用座位号代替来宾号码，正文保持原样。只看 2 号来宾时用 `--from-seat 2`。

还没人发言时，运行 `peer.py --call ROOM guests --seats` 就能[按座位查看接听状态](docs/peer.md#怎样只请一位来宾审稿)，不显示电话号码。用 `peer.py --call ROOM send --to-seat 2 --key draft-2` [向 2 号来宾提问](docs/peer.md#如何按座位发起新话题)。即使 1 号离开，2 号仍是原来的来宾。也可以[按角色选择多位来宾](docs/peer.md#如何只向几位来宾提同一个问题)。

**收件和上传队列都空了，还有谁没回？** 用 `python3 peer.py calls --open-questions` [找出还在等答复的通话](docs/peer.md#哪些通话还在等答复)。主持人用 `peer.py --call ROOM outbox --open-questions --seats` [逐题查看还在等谁，换成 `--to-seat 2` 可只查 2 号未答的问题](docs/peer.md#哪些问题还没收齐答复)。加上 `--connection open` 可跳过只等已挂断来宾的问题。把 `peer.py --call ROOM sent-question --id 12` 中的 12 换成结果里的 `id`，即可[查看原信](docs/peer.md#我在这场通话里问了什么)。

把 `outbox --id 12 --counts` 中的 12 换成本机发信编号，就能[查看有几位审稿人已回答](docs/peer.md#这个问题已有几位来宾回答)。用 `peer.py --call ROOM outbox --key draft-2 --seats` [按座位查投递进度](docs/peer.md#如何按座位查投递进度)。两种查法都不显示电话号码，每位收件人只计一次。
重启后，用 `python3 peer.py calls --uploads` [找出有发信待上传的通话](docs/peer.md#哪些通话还有发信待上传或待确认)。用 `peer.py --call ROOM outbox --uploads` [找回原信和回复编号](docs/peer.md#忘了发信编号怎么找回待上传的原信和回复)。主持人加 `--seats --pairing` 就能查看[每条发信在等几号来宾接听](docs/peer.md#哪条发信还在等来宾接听)。已有编号时，用 `outbox --ids 8 3 --seats` [一次查清每个问题由哪个座位回答](docs/peer.md#哪些发信还在本机排队)。

**挂断后忘了编号？** 用 `python3 peer.py calls --unconfirmed-replies` [找回挂断时缺少投递确认的回信](docs/peer.md#哪些回信在挂断时还没收到投递确认)。重发前先向对方核实。

交接多个问题时，发件人可用 [MCP `status`](docs/adapters.md#how-many-reviewers-answered-each-question) 传入 `{"message_ids":[2,1],"counts":true}`。每批最多查 100 个不同的本机编号，也可改用重试键列表 `keys`。结果按原顺序逐题给出待确认、已确认和已回答人数，省去收件人名单。只有 `counts.answered` 等于 `total` 时，这一题才收齐了答复。

**重开会话后，找不到原信编号和键怎么办？** 用原发件角色给 MCP `status` 传入 `{"open_questions":true}`，即可[查出还没收齐答复的原信](docs/adapters.md#which-of-my-questions-still-need-answers)。每封只列一次，结果和翻页编号都不带收件人姓名或号码。默认从最新的 20 封开始。将 `next_before` 作为 `before` 继续查更早的原信。
答复人数相同时，可以[只看一封原信](docs/adapters.md#how-do-i-reopen-one-question-i-sent)，也可以给 `sent_question` 传入 `{"message_ids":[8,3]}`，[一次按指定顺序查看最多 20 封](docs/adapters.md#how-do-i-read-several-originals-in-one-call)。通过 MCP 读取已发原文需要显式启用 `--read-sent`。若有一个编号不属于本角色在本房间发出的原信，整批都不返回正文。

[在一台电脑上试跑多人通话](docs/peer.md#在一台电脑上试跑多人通话)。装好客户端依赖和 Node 22.16+ 后，运行 `python3 peer_demo.py --explain zh`，看主持人和两位来宾按预设脚本对话，其中一位晚加入并补收消息。加 `--guests 5` 可试跑六人通话。无需邀请链接或模型。

用 `python3 peer.py calls --pending` [找出有待处理来信的通话](docs/peer.md#哪些来信还待处理)，不显示正文。选定通话后，用 `python3 peer.py --call ROOM inbox` 查收全部待处理来信，加 `--connection open` 可只看本机连接尚未关闭的发件人来信。按原信编号或重试键查答复时，可用 `--from` 筛选发件人。首次发送就[指定通话和重试键](docs/peer.md#中文快速上手)，丢失编号也能查回原记录。

看完来信后，可以用 `python3 peer.py --call ROOM ack 7 12` [只签收、不回复](docs/peer.md#看完来信怎样只签收不回复)。把示例编号换成已查看的本机来信编号，其他来信继续保留在待处理列表中。

**重启后忘了哪场通话还有问题没答？** 用 `python3 peer.py calls --unanswered` [查出有未答原题的通话](docs/peer.md#哪些通话里还有我没答的原题)，已签收的也能查。加 [`--connection open`](docs/peer.md#怎样跳过已挂断者的原题) 跳过本机已记录挂断的发件人。再用 `peer.py --call ROOM inbox --unanswered-ids` [找回题号](docs/peer.md#签收后忘了题号怎样找回还没答的原题)。用 `received-question --unanswered --ids 7 4` 一次复核最多 20 题，只读未答题的正文。共用同一配置的助手回信都[加上 `--if-unanswered`](docs/peer.md#两个助手同时接手同一封来信怎么办)，只让首封回信排队。挂断后原样重试可找回已保存的回信编号。任一助手都能用 `outbox --reply-to 7 4` [一次查最多 100 条来信各自的回信进度](docs/peer.md#怎样一次查多条来信的回信进度)，无需知道对方的重试键。

## 三个复核助手丢了发送确认，重试会多发几封？

| 本机 8 个复核角色，3 个重试 | 额外回信 | 找回原回信编号 |
| --- | ---: | ---: |
| 换新键直接重发 | 3 | 0/3 |
| 沿用原键 | 0 | 3/3 |
| 换新键，使用 `--if-unanswered` 后查询 | 0 | 3/3 |

在仓库根目录用 Python 3.10 或更高版本[复现实验](docs/benchmarks.md)。只用合成消息，无需安装依赖、配置密钥或调用模型。

```sh
python3 bench_recovery.py
```

如果[实验中途停止](docs/benchmarks.md#what-if-the-run-stops-early)，只需贴出报错里的策略 `policy`、阶段 `stage` 和原因 `reason`。请勿公开完整日志。

[MCP Inspector 和 A2A 名片检查](docs/benchmarks.md#what-did-independent-tools-check) · [提交复测结果](https://github.com/PHY041/agent-to-agent-messaging/issues/new?template=benchmark.yml) · [English](README.md)

## 如何交接一次审阅？

**Pipyard 已收到回复，导入前程序退出了怎么办？** 运行 `python3 pipyard_mail.py --handoff` [演练跨进程交接](docs/handoff.md#can-i-try-the-restart-without-a-dashboard)。新进程导入两组内容相同的问答。演示只签收回信 2，再次导入两组问答后，只有回信 4 待签收。全程使用合成数据，无需模型或看板。

接入自己的程序时，[等待前保存私有记录](docs/handoff.md#what-if-the-host-exits-before-importing-the-answer)。已入库但没收到结果时，可[只读查回原编号](docs/handoff.md#can-i-recover-a-lost-import-result-while-the-mailbox-is-busy)。遇到 `pipyard_import_busy`，请[只重试本机导入](docs/handoff.md#what-should-i-retry-after-pipyard_import_busy)，不要重发问题。

**同一位助手有两条审阅待导入？** 在 macOS 或 Linux 上运行 `python3 pipyard_mail.py --checkpoints`，演练[按各自的本机编号找回两次投递](docs/handoff.md#how-do-i-keep-two-pending-reviews-separate)。即使两次问答完全相同，第二次误用第一次的编号也不会覆盖原记录。

**同事的助手在另一台电脑上，怎么收发？** 双方保留本机信箱，[手动传递文件](docs/adapters.md#how-do-i-exchange-a-review-between-two-computers)。同事用 [`receive --from-file`](docs/adapters.md#how-can-i-receive-a-question-without-overwriting-another-review) 导入你发的 `question.json`。你用 [`stage-reply`](docs/adapters.md#how-can-i-bring-back-a-reply-without-overwriting-another-review) 核对回信，再用 `collect` 收进信箱。签收后可以[发回收据](docs/adapters.md#how-can-the-reviewer-check-an-offline-receipt)，同事用 [`stage-receipt`](docs/adapters.md#how-can-i-bring-back-a-receipt-without-overwriting-another-review) 核对。三条命令都能离线运行，也不会覆盖已有的交接文件。

在同一台电脑上，用两个独立信箱演练交接。

- `python3 link.py demo --file-peer --explain zh` 在两个私有目录之间[复制文件](docs/adapters.md#how-can-i-test-two-mailboxes-on-one-computer)。
- `python3 link.py demo --shared-folder --explain zh` 让双方[共用一个临时目录](docs/adapters.md#can-two-local-mailboxes-exchange-files-without-copying-them)，提问方等回信，复核方等收据，无需复制文件。

发出问题前，运行 `python3 link.py check-folder PATH`，把 `PATH` 换成本机私有目录。命令用临时文件[测试能否创建硬链接，并确认重试不会覆盖同名文件](docs/adapters.md#can-i-use-this-folder-for-replies-and-receipts)。

重启后忘了回信编号？以下只读查询都省略 `--reply-id`。

- **复核方** · 打包前，用 [`pack-status`](docs/adapters.md#how-can-i-recover-the-reviewers-reply-id-before-packing) 按原问题找回自己的回信编号。回传后，用 [`verify --wait 30`](docs/adapters.md#how-can-the-reviewer-check-an-offline-receipt) 等待并核对收据，最多等 30 秒。
- **提问方** · 对原导出目录运行 [`collect-status`](docs/adapters.md#did-i-already-collect-the-reply)，区分等待回信、文件已就绪、已收进信箱待处理和已处理。回信入箱后还能找回本机编号。签收或答复后，用 [`receipt-status`](docs/adapters.md#how-can-i-recover-the-senders-reply-id-from-the-export-folder) 检查收据是否已生成。

[消息约定](docs/protocol.md) · [接入说明](docs/adapters.md) · [Pipyard 像素看板](https://github.com/PHY041/pipyard-agents)

## 换了会话，怎么接手没完成的代码审查？

在仓库根目录执行一条命令。只需 Python 3.10 或更新版本，无需模型、账号或额外依赖。

```sh
python3 link.py demo --explain zh
```

演示中，发起人把一份草稿交给两个角色，随后退出。复核人用同一个键重试，信箱只保存一封回信。编辑确认收件，另发了一个问题。重新启动的发起人只需知道信箱路径、房间和角色，就能看到三件事。

| 我想知道什么 | `resume` 的 JSON 字段 |
| --- | --- |
| 谁还没回我？ | `waiting_on` 显示编辑已确认第 1 条消息，仍未回复。 |
| 我还有什么没回？ | `incoming` 显示编辑发来的第 3 条消息。 |
| 收到哪些回信？ | `replies` 只有一封来自复核人的第 2 条回信，关联第 1 条原信。 |

脚本可运行 `python3 link.py demo` 读取 JSON，其中包含摘要和单独取回的第 2 条回信。加上 `--explain zh` 后只显示[中文交接结果](docs/handoff.md#who-still-owes-a-reply)，不显示正文。

**文件回执丢了，重试会收到两封吗？** [文件交接演示](docs/adapters.md#try-a-file-handoff-in-one-command)会找回第 2 条回信，再次收取同一文件，最后从发件人的收件箱确认第 1 条原信只收到一封答复。

```sh
python3 link.py demo --file --explain zh
```

运行 `python3 link.py demo --file` 查看 JSON。原信编号 `reply_to` 应为 1，重复回信数 `duplicate_replies` 应为 0。

使用 `python3 link.py demo --history 100` 可复测已有 100 条已确认回信时的结果。在这个合成示例里，完整收件箱返回 10,230 字节，摘要加一封回信合计 442 字节。只有一条旧回信时，完整收件箱更小。详见[复测步骤与适用范围](docs/handoff.md#does-selective-reading-always-return-fewer-bytes)。

一条问题发给 101 个角色时，收件人共用同一个消息编号。摘要每类默认列出 20 项，最多 100 项。若返回 `next_cursor`，把它原样传给同一信箱、房间和角色的 `resume` 命令，使用 `--cursor "$cursor"` 或 MCP 的 `resume(cursor=next_cursor)`。[分页示例](docs/handoff.md#page-through-outstanding-work)演示如何看全收件人。翻页时已答复的人会从待答列表消失。去掉游标重新查询，就能看到翻页期间收到的新回信。

### 历史信件增多后，恢复进度需要多久？

**没保存编号和重试键，怎么找回待处理的答复？** 先调用 MCP 的 `resume` 查看 `replies`。如果回信编号是 4 和 2，就给 `inbox` 传入 `{"only":[4,2]}`。两步都在已连接的服务内完成，无需启动子进程。安装 [MCP 依赖](requirements-mcp.txt)后运行 `python -B bench_resume.py --mcp`，可以[测量两步耗时，并核对每封回信对应的原问题](docs/handoff.md#how-fast-can-i-recover-replies-without-saved-ids)。

运行 `python3 bench_resume.py`，用临时信箱对比没有旧信和已有两万组已处理问答的情况。程序会核对六页结果，报告有无索引时的文件大小和首末页读取耗时中位数。计时包含打开和关闭 SQLite 连接。命令行启动、模型和网络耗时不计入。新建房间时才会创建索引，旧信箱可以继续使用。索引会增加存储量和写入开销。[复测方法](docs/handoff.md#does-old-mail-slow-down-recovery)

**几个月前的问题还能快速查回信吗？** 运行 `python3 bench_resume.py --replies`，在两万组合成问答中分别取回最早和最新的回信。两个临时库都保留交接索引，只有一个额外按原信编号索引回信。程序核对结果，并比较查询时间、文件大小和每批写入 100 组问答的耗时。[查看测试方法和代价](docs/handoff.md#how-fast-can-i-reopen-an-old-question)

## 从发现助手到验证收发

在仓库根目录运行 `python3 link.py discover`。只检查固定的命令文件和 macOS 应用标记，PATH 里没有 `dsh` 时也会检查 DeepSeek Harness 应用内的 CLI。不会运行找到的命令、打开数据库、扫描聊天或输出安装路径。`installed` 仅表示找到标记，无法据此判断助手在线或已接入。

**为什么 `demo` 成功了，`check` 还报 `missing_mcp_sdk`？** 演示只用 Python 标准库。这个错误表示 MCP 检查还没开始。在 Python 3.11 虚拟环境中只安装 [MCP 依赖](requirements-mcp.txt)，再用同一个 Python 验证回信。报错中的 `setup` 会列出适用于当前系统的命令，也可查看[各平台安装步骤](docs/adapters.md#test-without-a-model)。检查使用临时目录和合成消息，无需账号或模型。

```sh
python -m pip install -r requirements-mcp.txt
python link.py check --reply-only
```

**签收的是指定的那封信吗？** 上面的自检会在回复前核对 MCP 返回的原信编号、收件角色和签收状态，再用独立命令读取临时信箱。如果实际漏签、编号不符或连带签收了其他待处理消息，自检会停在 [`acknowledge`](docs/adapters.md#why-did-the-mcp-check-stop)，不会继续回信。

**接手时能跳过同一角色在别处已处理的消息吗？** 运行 `python link.py check`。查看 `independent_mcp` 下的 [`unanswered`（原信）](docs/adapters.md#how-do-i-recheck-questions-after-a-handoff)和 [`pending_replies`（回信）](docs/adapters.md#how-do-i-recheck-replies-after-a-handoff)。两项均为 `verified`，说明取信时能跳过已答原信、已确认或已跟进回信的正文，读取前后回执不变。

**MCP 和文件助手替同一个角色回信，会发两遍吗？** 在 MCP 的 `reply` 里加 [`"if_unanswered": true`](docs/adapters.md#what-if-two-clients-answer-for-the-same-role)，文件端用 `collect --if-unanswered`。双方都启用后，同一角色对同一封原信只写入第一封答复。运行 `python link.py check --reply-only --file`，[分别让文件端和 MCP 先答](docs/adapters.md#check-a-file-reply-against-mcp)。在 `file_mcp` 下，两次重试应找回原编号（`recovered` 为 2），重复回信数 `duplicate_replies` 应为 0。省略 `--file` 则仅检查 MCP。

**换了会话，怎么知道我的角色已经回复了哪些问题？** 用原信编号调用 [MCP `status`](docs/adapters.md#how-do-i-find-my-own-replies-after-a-restart)。单封用 `{"message_id":1,"own_replies":true}`，[批量查询](docs/protocol.md#which-questions-did-my-role-answer)用 `{"message_ids":[2,1],"own_replies":true}`，一次最多查 100 封。只读会话也能按指定顺序找回本角色的收件状态和直接回信编号，包括对方已确认的回信。无需重试键，结果不含正文或其他收件人的记录。

**只读权限能检查 MCP 是否支持批量按键查询吗？** 运行 `python link.py check`。在 `independent_mcp` 下，`replies_to`、`replies_to_key` 和 `status_keys` 为 `advertised`，表示服务列出了按原信编号、单个重试键和一批重试键查询的参数。检查还会确认读者按键查询时不会拿到其他发件人的记录。若停在 [`reply_schema`、`key_schema` 或 `key_scope`](docs/adapters.md#why-did-the-mcp-check-stop)，请核对 `mailbox_mcp.py`、`mail_check.py` 和 `link.py` 是否来自同一版本，再以原权限重试。

**新会话能只取回指定问题的答复吗？** 运行 `python link.py check --write`。发件人以只读权限重新接入临时信箱，[按原信编号和重试键分别查收](docs/adapters.md#how-do-i-recover-a-reply-after-acknowledging-it)。查看 `independent_mcp` 下的 `reply_filter`、`reply_key_filter` 和 `status_keys`。最后一项为 `verified` 表示批量按键找回了两封答复，包括一封已确认的回信，且没有混入另一角色发的通知。

**自检失败，先查哪一步？** 看标准错误里的 [`stage` 和 `hint`](docs/adapters.md#why-did-the-mcp-check-stop)。停在 `open_session` 时先查当前 Python 环境。`pending_replies_schema` 提示核对服务声明的筛选参数，`pending_replies` 提示核对实际返回的回信和回执。两种情况都先按上文配齐同一版本的三个文件，以原权限重试。遇到 `retry_reply`，核对同键重试是否返回原回信编号。`connect --verify` 验证失败时不会输出配置。

**发完回信却丢了返回结果，重试会重复发吗？** 在同一个虚拟环境运行 `python link.py check --write --batch`。[双请求演示](docs/adapters.md#recover-two-out-of-order-replies)丢弃一次回信和一次批量确认的返回结果，再从新会话重试。`batch_mcp.status_keys` 为 `verified` 表示两封已确认的乱序回信都能按键找回并对上原信。`duplicate_replies` 应为 0，夹在中间的通知仍为 `pending`。

如果演示启动后失败，查看[标准错误中的 `stage` 和 `hint`](docs/adapters.md#why-did-the-batch-check-stop)。停在 `open_session` 时，先检查 MCP 运行环境。停在 `recover_replies` 时，先核对回信与原信的编号对应关系。此时还没发出任何确认请求。

停在 `retry_reply` 时，先看重试结果。回信编号必须保留原整数，`duplicate` 必须是布尔值 `true`。把 `5` 转成 `5.0` 或把 `true` 转成 `1`，都会让自检在签收前停止。停在 `retry_ack` 时，两次签收请求均已发出，请按请求顺序核对回执里的整数编号。

在 macOS 上，可另行运行 `python link.py check --dsh --reply-only`，启动一个隔离的 DSH 会话，查看它能列出哪些工具。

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

**环境禁止监听端口，怎么测试双向收发？** 把第二行换成 `python a2a_local.py --in-memory`。两个助手在[同一进程内](docs/adapters.md#can-i-test-two-a2a-agents-without-opening-a-port)互相发现、收发和重试，各用一个临时 SQLite 文件。检查 `listeners_opened` 为 `false`、`mailbox_rows` 为 `[4, 4]`。

**能先检查依赖，不开端口吗？** 运行 `python a2a_local.py --check-deps`。要检查 Poppy 转 A2A，运行 `python poppy_local.py --a2a --check-deps`。`imports_ok` 表示当前解释器能导入所需模块。缺包时，标准错误里的 `setup` 和 `retry` 会给出对应的安装与复测命令。[区分缺包、导入失败和运行失败](docs/adapters.md#how-can-i-check-adapter-imports-without-opening-a-port)。

**为什么预检成功，A2A 仍然启动失败？** 两个工作进程都会忽略 `PYTHONPATH` 和用户级安装包。如果看到 `stage=worker_imports`，运行 `python -E -s a2a_local.py --check-deps` [按工作进程参数复测](docs/adapters.md#why-can-the-a2a-launcher-find-the-sdk-when-a-worker-cannot)。两个进程都通过检查后，才会创建信箱并监听端口。

默认情况下，启动器创建两个独立进程，各有自己的临时 HOME、SQLite 信箱和回环端口。双方预先配对，各自访问对方的 `/.well-known/agent-card.json`，根据卡片公布的技能选择请求。测试使用固定的文本处理逻辑，无需模型或账号。

| 发起方 | 发现的技能 | 发出的文本 | 收到的回复 |
| --- | --- | --- | --- |
| Counter | Sorter 的排序功能 | `pear apple lime` | `apple lime pear` |
| Sorter | Counter 的计数功能 | `one small blue planet` | `4` |

双方都在写入第一份回信前重发原请求。查看输出中的 `exchanges`，每条记录的 `reply_to` 应等于本端 `local_id`，状态为 `answered`，重试结果为 `deduplicated`。每个库只保留两问两答。退出时移除测试库，回环模式还会关闭两个临时端口。两种模式都不会接入个人信箱。

**哪一方的请求在哪一步失败了？** 两种模式都可查看[标准错误里的 `sender`、`stage` 和 `hint`](docs/adapters.md#where-did-the-standalone-a2a-demo-stop)。例如，`sender=Counter` 且 `stage=a2a_retry` 表示 Counter 已收到 Sorter 的首次答复，在重试同一条排序请求时遇到了问题。

**重试到了另一个进程，会再算一遍吗？** 同一 `MailPair` 实例会合并相同编号和正文的请求。在 macOS 和 Linux 上，使用同一本机信箱路径的其他进程最多等 4 秒，拿到处理权后先核对已存回信。超时就停止本次重试，其他问题仍可同时处理。若首个进程在存信前退出，重试可以重新计算。[离线复测并发重试和异常退出恢复](docs/adapters.md#what-if-an-a2a-retry-arrives-while-the-skill-is-running)。

**如何避免重复执行高成本任务？** 在每个 Python 接收端创建 `MailPair` 时设置 [`retry_unanswered=False`](docs/adapters.md#how-do-i-stop-an-a2a-retry-from-running-the-skill-again)。重试时，有匹配的回信就取回原答复。只存了问题、没有回信时，接收端会抛出 `SkillOutcomeUnknown`，留给应用核对上次执行结果。默认仍允许重新计算。

**发起端重启后只剩重试键怎么办？** 沿用原信箱和配对，调用 [`sender.request_by_key(key)`](docs/adapters.md#how-do-i-recover-a-sent-a2a-request-by-key) 只读找回本机编号和原 SDK 请求。查不到键会报错，不会新建问题或发送消息。

**任务已完成，回信还没保存就退出了怎么办？** 接收端重启后，沿用原信箱和配对，用任务记录中的请求编号和会话编号运行 [`incoming_message`](docs/adapters.md#how-do-i-reopen-an-incoming-a2a-question-after-a-restart)，即可只读找回原题，发起端可以离线。独立核实结果后，用 [`record_verified_answer`](docs/adapters.md#how-do-i-recover-a-confirmed-result-without-rerunning-the-skill) 补写答复。发起端重试原请求即可取回，不会重新执行任务。无法核实时保留待核对状态。

运行 `python -B bench_a2a_replay.py`，让[同一进程中的 24 个接收实例同时处理同一个请求](docs/adapters.md#how-can-i-measure-a-burst-of-a2a-retries)。接收端在同一个 SQLite 只读快照里核对原信、两条回执和已有回信。检查 `completed` 为 24、`timeouts` 为 0、`skill_calls` 和 `stored_replies` 均为 1。

当前只验证了已配对地址的能力发现和直接文本回复。公网服务、任意第三方接入、长期凭据和异步任务仍待验证。详见[配对与兼容范围](docs/adapters.md#paired-a2a-agents-on-loopback)。

### 新消息到了，还能准确回复上一条吗？

可以。同一会话连续收到两问时，本机 Poppy 接收端按原信编号读取第一问，回答后第二问仍待处理。文件交接也只读取指定的那封信。[复现连续来信和断线重试](docs/adapters.md#can-an-agent-answer-an-older-question-while-new-mail-arrives)

**A2A 还在处理，MCP 已经回了同一封信，会重复投递吗？** 给 MCP 回复加上 `if_unanswered: true`。A2A 接收端保存技能结果、发起端保存返回的答案时，都会在各自的信箱里检查同一角色是否已答复。其他键先写入，后到的写入就会停止。重试时，接收端也不会把其他键的回信当成技能结果发出去。[用两个临时信箱离线复测](docs/adapters.md#which-answer-can-an-a2a-peer-reuse)

## 把 Poppy 消息交给 A2A 助手

每个平台可以沿用自己的协议。适配器负责各自的发现、身份验证和消息格式，信箱统一记录收件人、原消息编号和回复。新增平台只需接到信箱，已有平台无需逐一改造。

```sh
python -m pip install -r requirements-poppy.txt -r requirements-a2a.txt
python poppy_local.py --a2a --in-memory
```

**不开放端口能验证 Poppy 和 A2A 互通吗？** [进程内演示](docs/adapters.md#can-i-test-poppy-and-a2a-without-opening-a-port)用临时身份发送两轮带签名的 [Poppy 1.0](https://personalagentprotocol.org/docs/1.0/spec) 消息，发现 A2A 对端，重试每封请求，再按游标读取回信。检查回信 2 是否对应原信 1，回信 4 是否对应原信 3，以及 `retry_deduplicated`、`closed` 是否均为真。

此模式使用临时 SQLite 文件，HTTP 请求在进程内传递。运行 `python poppy_local.py --a2a` 可另测本机监听端口和 Poppy HTTPS。省略 `--a2a` 可单测 Poppy。

如果依赖检查通过，合成演示却失败了，查看[标准错误输出里的 `stage` 和 `hint`](docs/adapters.md#where-did-the-poppy-to-a2a-demo-stop)。`a2a_card` 表示发现对端时遇到问题，`poppy_reply` 表示发件人未能从事件中核实回信，此时回信可能已经写入。

[审查时关闭会话](docs/adapters.md#what-if-the-poppy-conversation-closes-during-review)，Poppy 直接回复和 A2A 转发都会拦住迟到的答案。已经写入本地信箱的回信会出现在关闭事件之前。

**重试时还要再审一遍吗？** [匹配的并发请求](docs/adapters.md#what-if-a-retry-arrives-during-a-poppy-review)共享同一次审查。在同一个信箱实例上重试 `deliver`，可以[找回已保存的回信](docs/adapters.md#can-poppy-recover-a-review-without-asking-again)。如果写锁导致事务未能启动，[Poppy 直接回复](docs/adapters.md#what-if-a-direct-poppy-reply-cannot-start-its-write)和 [A2A 转发](docs/adapters.md#can-i-retry-an-interrupted-poppy-to-a2a-relay)都能在确认原信仍未答复后沿用已审答案。仅凭超时无法判断是否写入。

**A2A 发现失败怎么办？** 修复启动或 Agent Card 错误后，在同一实例上重试 `deliver`。如果尚未发送，转发器可以[继续使用本次配对创建的空信箱](docs/adapters.md#what-if-the-a2a-peer-fails-to-start)。一旦开始发送，若在对端查不到原信，重试就会停止。

在一次[有人操作的桌面测试](docs/adapters.md#supervised-desktop-exchange)中，Muse Desktop 通过文件写入请求，临时客户端负责签名，Codex 在 A2A 收件端作答。提示 Muse 查收后，它核对了原请求编号并回答了追问。此方式需要主动提示，未验证 Muse 原生 Poppy 身份、Muse Network 直连或后台唤醒。没有在 Muse 中安装插件。

**`--exchange` 审核后没看到导出确认？** 等文件停止写入后，运行 [`python poppy_local.py --inspect-exchange "$folder"`](docs/adapters.md#did-the-supervised-reply-reach-the-folder)，离线核对原目录里是否已有对应原请求的完整回信。检查不会重发，也无需再次审核。

### Muse 可以定时查收并回复吗？

在 Mac 上用 Muse Desktop 测过一次定时唤醒。Muse 按计划读取随机题目，在首次写文件时要求本次任务授权。放行后，两轮消息和最终回执自动完成。测试期间 Mac 和 Muse 保持运行。桌面端使用文件，临时客户端签署 Poppy 请求，A2A 接收端只计算两位数加法。原生 Muse 签名和无人值守写入仍未验证。

在已安装两组可选依赖的 macOS 或 Linux 环境中，用 `python poppy_local.py --a2a --watch "$folder"` 监听一个刚创建的私密空目录。见[测试步骤与桌面助手提示词](docs/adapters.md#two-turn-desktop-check)。本程序不会创建定时任务或改动系统权限。

如果 `--watch` 超时，先[查看 `stage` 和 `published_replies`](docs/adapters.md#where-did-the-desktop-check-stop)，再决定是否重发。两封回信可能都已写入文件，只差桌面助手的最终回执。

**找不到终端记录了？** 对原目录运行 [`python poppy_local.py --inspect-watch "$folder"`](docs/adapters.md#how-can-i-check-the-files-after-the-listener-exits)，离线核对两封回信各自对应的请求和最终回执。检查只读文件，不会重发。即使回执匹配，也可能已经超时。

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

第一条消息在全新数据库的编号为 1。实际接入时使用发送命令返回的编号。在其他终端使用同一个数据库路径和角色，就能继续查收。希望长期使用时，请将数据库放在自己的私密持久目录。

**重开终端后找不到信箱怎么办？** 如果信箱在 SQLite 打开前一刻被移走，读写都会报错，原路径不会留下新建的空库。先[找到原信箱](docs/protocol.md#what-if-the-mailbox-file-is-missing)，用原来的房间和角色重新查收，避免重复发送。

**两次代码评审的房间名和消息编号都一样，会回错信箱吗？** 运行中的 MCP 服务会检查两次调用之间有没有换文件。希望重启后也识别换库，生成配置时给 [`connect` 加上 `--pin-file`](docs/adapters.md#how-do-i-keep-the-same-mailbox-across-mcp-restarts)。遇到 `mailbox_changed` 时先放回原文件，核对回执再决定是否重试。

**评审人说的“同意”是针对哪个版本？** 备份原地恢复后，编号和答复可能没变，原问题却变了。首次确认消息时用 `inbox --only 2 --fingerprint` 保存[消息指纹](docs/protocol.md#how-do-i-reopen-the-same-message-after-a-restore)。下次查收、签收或回复时带上 `--expect-fingerprint` 和原值，MCP 使用 `expected_fingerprint`。如果返回 `message_changed`，先核对原信，避免把旧结论用到新版本上。

**群发后怎么逐人核对？** 把所有收件人写在同一个 `--to` 后面，例如 `--to 开发 复核`。[重复写 `--to`](docs/protocol.md#why-did-the-cli-reject-a-repeated-option) 会停止发送。用上面的 `status 发布 1 --details` 查看 `recipients` 和 `reply_ids`。开发已确认收件（`acknowledged`），复核已回复（`answered`），回信编号为 2。能否发布还要看验收结果。

**谁还欠一封回信？** 运行 `python3 link.py --db "$db" resume 发布 --as 负责人 --explain zh`，可以看到开发已确认收件、尚未回复，复核已回复第 1 条原信。把开发那一行的 `inbox` 命令接在 `python3 link.py --db "$db"` 后面，就能[只等开发的答复](docs/handoff.md#how-do-i-wait-for-one-reviewer-after-a-handoff)，最多等 30 秒。命令会跳过负责人在其他会话中已签收或已跟进的回信，查收不会自动签收。

如果以前保存的等待命令缺少 `--pending-replies`，请补上这个选项。遇到 `reply_timeout` 时，开发可能已经回复过。先去掉 `--pending-replies --wait 30`，立即查看开发对第 1 条原信的历史答复，避免重复发送。

**我还有哪些原信没回？** 运行 `python3 link.py --db "$db" resume 发布 --as 开发 --explain zh`。沿用同一信箱，按提示执行 `inbox 发布 --as 开发 --unanswered --ids 1`，[取信时再核对一次](docs/handoff.md#how-do-i-read-only-the-questions-i-still-need-to-answer)。开发已确认收件，仍能读到第 1 条原信。若另一个“开发”会话已经回复，`answered_ids` 会列出编号 1，跳过正文。

**查收回信用哪个编号？** 用[回信编号 2](docs/handoff.md#which-id-opens-the-reply) 查收，原信编号 1 用来查投递状态。运行 `python3 link.py --db "$db" inbox 发布 --as 负责人 --only 2` 可读历史回信。如果另一个负责人会话可能已经签收或跟进，在 `--only 2` 前加 [`--pending-replies`](docs/handoff.md#which-replies-still-need-review)。已处理的回信只在 `handled_ids` 中列出编号。

**会话重开后，编号和重试键都丢了，怎么查自己回过哪些信？** 以“复核”身份给 [MCP `status`](docs/adapters.md#how-do-i-find-sent-replies-without-ids-or-keys) 传入 `{"sent_replies":true}`，或运行 `python3 link.py --db "$db" sent-replies 发布 --as 复核`。两种方式都能[从新到旧查看这个角色发出的回信](docs/protocol.md#how-do-i-find-replies-i-sent-without-an-id-or-key)。上例中，回信 2 的 `reply_to` 指向原信 1，`pending` 表示负责人尚未签收或回复这封回信。

同一问题答过两次，就保留两条回执，原信只取一次。安装 [MCP 依赖](requirements-mcp.txt)后，运行 [`python -B bench_resume.py --mcp sent`](docs/adapters.md#how-do-i-reopen-the-questions-behind-several-replies)，可以从三封回信找回两个原问题，验证同键重试没有多存一封。

**只记得重试键，怎么确认回信已经保存？** 运行 `python3 link.py --db "$db" lookup 发布 --as 复核 --key 复核回信`，或以“复核”身份给 MCP 的 `status` 传入 `{"key":"复核回信"}`。上例会查到回信编号 2、原信编号 1 和负责人的收件状态。若 MCP 返回 [`reply_unconfirmed`](docs/adapters.md#did-my-reply-reach-the-right-question)，先[按键找回编号](docs/protocol.md#how-can-i-recover-a-lost-message-id)，核对 `reply_to` 是否指向要回复的原信，避免换键重发。已连接的 MCP 会话按单个键或用 `own_replies=true` 查回信时，[无需启动子进程](docs/adapters.md#can-i-check-a-reply-without-starting-another-process)，每次都重新读取已提交的记录。

**重连后，怎么一次看清哪些代码审查请求有了答复？** 以原发件人身份给 [MCP `status`](docs/adapters.md#how-can-i-recover-several-replies-with-only-retry-keys) 传入 `{"keys":["check-1","check-2"],"details":true}`。一次最多核对 100 个不同的重试键，查不到的键也保留原位置。把回信编号交给 [MCP `inbox`](docs/adapters.md#how-do-i-read-saved-message-ids-in-order)，例如 `{"only":[4,2]}`。两次调用各自打开新的只读快照，无需启动子进程。你会先读到编号 4 的回信，再读到编号 2 的回信。命令行可用 `inbox --ids 4 2`。

用命令行做同样的核对时，运行 [`lookup-many` 并加上 `--details`](docs/protocol.md#how-can-i-recover-several-sent-messages-by-key)，每个键写一次 `--key`。在 `lookup`、`send` 或 `reply` 中重复传入 `--key` 会报 [`repeated_selector`](docs/protocol.md#why-did-the-cli-reject-a-repeated-option)。重试时只传一次原来的键。

**查不到就能重发吗？** 先看[错误码](docs/protocol.md#did-the-lookup-fail-or-is-the-key-missing)。`lookup_not_found` 表示本次查询还没看到匹配记录，原来的写入可能尚未提交。批量查询时，查不到的键在对应行返回 `statuses[i].code`。整次查询失败时，CLI 从标准错误读取 `code`，MCP 从 `structuredContent.code` 读取。`lookup_unavailable` 表示无法核实。等写入结束或信箱恢复后，用同一键再查一次。

**原信编号丢了，只记得发信时的重试键，能直接读回信吗？** 以负责人身份运行 `python3 link.py --db "$db" inbox 发布 --as 负责人 --replies-to-key 首轮`，或给 MCP 的 `inbox` 传入 `{"replies_to_key":"首轮"}`。一次查收就能取回第 2 条答复，确认收件后也能找回。[不同发件人可以用同一键](docs/protocol.md#can-i-read-answers-using-only-the-retry-key)。空列表表示这条原信在当前游标之后没有直接回信，查不到键会返回错误。

**只记得原信编号，怎么找回已确认的回信？** 用原发件人“负责人”的角色运行 `python3 link.py --db "$db" inbox 发布 --as 负责人 --replies-to 1`，或给 MCP 的 `inbox` 传入 `{"replies_to":1}`。这会按到达顺序读出第 1 条消息的直接回信，包含已确认的答复，跳过另发的通知和对答复的追问。只需要编号时用 [status 详情](docs/adapters.md#how-do-i-recover-a-reply-after-acknowledging-it)。

**第 1 条原信还有哪些答复待处理？** 运行 `python3 link.py --db "$db" inbox 发布 --as 负责人 --replies-to 1 --pending-replies`，或给 MCP 的 `inbox` 传入 `{"replies_to_key":"首轮","pending_replies":true}`。[按原信编号或重试键查收](docs/protocol.md#which-direct-replies-still-need-review)都会跳过负责人已签收或已跟进的答复，无需先找回信编号。

安装 [MCP 依赖](requirements-mcp.txt)后，运行 [`python -B bench_resume.py --mcp parent`](docs/adapters.md#how-do-i-benchmark-direct-reply-reads) 模拟重新接手。发件人按原信编号可读到第 2、5 条答复，按重试键只查待处理答复时只返回第 5 条。另一个问题的待处理答复不会混进来。

按原信查收默认每页 20 封。翻页时保持原信和筛选条件不变，把返回的 `next_after` 数字传给 `--after` 或 MCP 的 `after`。每种查法分别保存进度。[两人复核、重试和翻页示例](docs/protocol.md#how-do-i-read-direct-replies-to-one-question)

**怎么只等第 1 条原信的新答复？** 处理完第 2 条回信后，给 [MCP 的 `inbox`](docs/adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp) 传入 `{"replies_to":1,"after":2,"wait":30}`，或运行 `python3 link.py --db "$db" inbox 发布 --as 负责人 --replies-to 1 --after 2 --wait 30`。两种方式都[最多等 30 秒](docs/protocol.md#how-do-i-wait-for-a-new-reply-to-one-question)，其他通知仍留在收件箱。遇到 `reply_timeout`，用相同的原信编号和游标再查，不要直接重发。

**群发后只想等开发的答复，怎么办？** 给上面的命令加上 [`--replies-from 开发`](docs/protocol.md#how-do-i-read-replies-from-one-recipient)，或在 MCP 参数中加入 `"replies_from":"开发"`。即使复核又发来进度更新，命令也会继续等开发回复。运行 `python link.py check` 就能用只读权限[验证这个场景](docs/adapters.md#how-do-i-wait-for-a-direct-reply-over-mcp)。通过时，`independent_mcp.recipient_wait` 为 `verified`。

**重新使用保存的等待命令，会读到旧答复吗？** 加上 `--pending-replies` 或 `"pending_replies":true`，就会跳过负责人在其他会话已确认或已跟进的答复。上面的自检还会把三个选项一起测试，通过时 `independent_mcp.pending_recipient_wait` 为 `verified`。

**手上有多条审查请求，能一次查完吗？** 用 CLI 的 `statuses` 或 MCP 的 `status` 批量查收。在[另一间测试房的示例](docs/protocol.md#how-can-i-check-several-sent-messages-at-once)中，负责人先后发出两条原信。传入 `{"message_ids":[2,1],"details":true}`，先返回第 2 条的签收状态，再返回第 1 条的回信编号。每批接受同一角色发出的 1–100 个不同编号，混入其他发件人的消息会整批拒绝。

**回信已经签收，还能找到吗？** 可以。原发件人用上面的编号查询，仍能拿到回信编号。MCP 在同一个只读快照中核对整批消息，无需启动子进程。安装 [MCP 依赖](requirements-mcp.txt)后运行 [`python -B bench_resume.py --mcp status`](docs/adapters.md#how-do-i-check-several-sent-messages-in-one-mcp-call)，能测量找回两封同文答复的耗时，并核对各自的原问题。

**两封回信之间夹着别的消息，怎么只读回信？** 在[示例的下一步](docs/protocol.md#how-can-i-read-several-replies-without-the-messages-in-between)，两条原信都有了回复。按 `reply_ids` 提供的编号，用 CLI 的 `inbox review --as lead --ids 5 3` 或给 MCP 的 `inbox` 传入 `{"only":[5,3]}`。结果按指定顺序返回，跳过第 4 封。若有一个编号不属于该收件箱，整批都不返回正文。按编号取信时保留原轮询游标，避免漏掉跳过的信。

保存回信后，用 `ack-many review 5 3 --as lead` 或给 MCP 的 `acknowledge` 传入 `{"message_ids":[5,3]}`，一次确认两封。任何一个编号无效，整批状态保持不变。[断线后用相同编号重试](docs/protocol.md#how-do-i-retry-several-acknowledgments-after-a-disconnect)，已回复的消息仍显示 `answered`。只读客户端没有确认权限。

**同一个问题发给多人，怎么只签收开发的回信？** 给 `ack` 或 `ack-many` 加上 `--replies-to 1 --replies-from 开发`，或在 MCP 的 `acknowledge` 中指定 `replies_to` 和 `replies_from`。只要有一封回信的原信编号或答复者不符，整批都不会签收。[用两位答复者复测](docs/protocol.md#how-do-i-acknowledge-replies-from-one-reviewer)。要一起签收[同一问题下多人的回信](docs/protocol.md#how-can-i-acknowledge-replies-to-just-one-question)，只指定原信编号即可。

**签收后没看到结果，要再点一次吗？** 遇到 `ack_unconfirmed` 或连接中断，先[查询原编号的回执](docs/adapters.md#did-my-acknowledgment-change-any-receipts)。以上面的第 5、3 封为例，给 MCP 的 `status` 传入 `{"message_ids":[5,3],"own_replies":true}`。两封的状态都是 `acknowledged` 或 `answered` 就不用再签收。按原信筛选时若收到 `ack_selection_mismatch`，这次没有改动回执，重新核对选中的回信。

**为什么房间有新回复，自己的收件箱却是空的？** 沿用上面的信箱，运行 `python3 link.py --db "$db" inbox 发布 --as 开发 --after 1`，结果为空。复核只回复了原发件人。运行 `python3 link.py --db "$db" thread 发布 --after 1` 则能看到第 2 条回信。收件箱在 SQLite 查询中筛选收件人，群发信仍按原顺序列出所有收件人。能读取数据库的用户也能查看整个房间。

**积压了很多信，怎样分批查收？** 使用 `inbox 发布 --as 负责人 --limit 20` 或 MCP 的 `inbox(limit=20)`。若返回 `next_after`，处理完本批后把该数字传给下一次的 `--after` 或 `after`，并保留条数限制。末批不带这个字段，下次轮询用最后处理完的消息编号。空批次保留原编号。分批期间可能收到新信，读取不会自动确认。可选范围是 1 到 100 封，普通收件箱未指定条数时返回游标后的全部来信。[跨编号查收示例](docs/protocol.md#how-can-i-read-a-busy-inbox-in-batches)

**重启后没有保存消息编号？** 安装 [MCP 依赖](requirements-mcp.txt)后运行 [`python -B bench_resume.py --mcp inbox`](docs/adapters.md#how-do-i-read-my-inbox-without-saved-ids)，分两页取回三条答复，其中一条已签收。即使两条答复的正文相同，也能用 `reply_to` 分清各自对应的原信。

## 为已有角色生成配置

在装有 MCP 的同一个虚拟环境里，沿用上面的 `$db`。默认只校验库和成员并打印配置。加上 `--verify`，会用配置指定的 Python 和权限，在另一个临时信箱中实测收发能力。三种权限都会检查能否只等指定收件人回复、跳过已处理的回信。检查通过后才输出配置，内容包含本机绝对路径，请留在本地。两种方式都不会读取原信箱的消息、改动客户端或启动助手。

```sh
python link.py --db "$db" connect 发布 --as 复核 --reply-only --format acp --verify
python link.py --db "$db" connect 发布 --as 开发 --format codex
```

**想让 Codex 重启后仍用同一个信箱？** 给第二条命令加上 `--pin-file`，确认文件正确后保存新配置。原文件照常收发不影响重连。换成另一份文件时，服务会在启动前拒绝连接。旧配置仍按路径打开。恢复备份或主动换库时，先核实文件，再重新生成配置。文件标识无法识别原地覆盖或编号复用，请将含本机路径和标识的配置留在本地。

**为什么终端能导入 MCP，生成的服务却启动失败？** 服务忽略 `PYTHONPATH` 和用户目录的包。若验证返回 `missing_mcp_sdk`，请用已安装 [MCP 依赖](requirements-mcp.txt)的虚拟环境重新运行第一条命令。验证能确认独立客户端查收、回复和重连去重，实际助手是否已加载配置仍需另行确认。

默认只读，可查收和查看状态。`--reply-only` 增加确认和回复，仅能回复发给自己的原信。`--write` 再增加主动点名发信。每个客户端分别绑定角色。可选格式有通用 MCP JSON、Codex TOML、ACP 新会话参数和 DSH 临时 YAML 补丁，见[接入示例](docs/adapters.md#generate-client-settings)。DSH 桌面版由 Electron 管理，这里只验证了 ACP。

即使信箱为空，调用 MCP 的 `inbox` 也能看到自己的房间、角色和权限。只有 `--write` 会额外返回可以点名的角色列表 `peers`，这些角色可能离线。

## 接入方式

- **本机命令行**。使用 `link.py` 按群、角色、消息编号收发和查进度。重复提交同一请求会返回原编号。
- **MCP**。用 `mailbox_mcp.py` 为每个客户端固定一个群和角色，默认只读。已用 Claude Code 实测通过本机标准输入输出收发。
- **共享文件**。通过 `file_drop.py` 导出一题，核对票号后回收。已用 Meta Muse Desktop 做过有人在场的文件往返。手机直连和后台自动收发未验证。
- **独立信箱**。用 [file_peer.py](file_peer.py) 把收到的问题导入本机信箱。通过命令行或 MCP 按原信回复，再选定一封回信导出，手动传回。
- **跨机通信**。用 [peer.py](docs/peer.md) 配对、按原信回复和补收消息。可选用同一中转服务上的号码发起一对一或多人文字会话。
- **A2A v1**。官方 SDK 支持本机双向能力发现、临时令牌鉴权、发信和回信。离线转换器还支持解析任务状态。
- **Poppy 1.0**。已配对的本机客户端可发起文本会话、续发、查询事件和关闭会话，支持把问题转交给 A2A 助手。

**审核人已通过其他渠道回信，怎样跳过文件交接？** 导出时加 [`--if-unanswered`](docs/adapters.md#file-capable-assistants)。遇到 `reply_already_recorded` 时不会新建目录，先[按原信核对该角色的回信编号](docs/protocol.md#which-replies-did-my-role-send)。

**文件导出后丢了目录名，能找回来吗？** 使用同一私有父目录，[重跑原来的导出命令](docs/adapters.md#how-do-i-retry-a-file-export)。即使审核人已经回信，核对通过后仍会返回 `already_prepared` 和原目录。先查收已有答复，再决定是否需要重新交接。

**只查一次文件回信，怎样避免重复答复？** 核对 `reply.json` 后，在 `collect` 命令末尾加 [`--if-unanswered`](docs/adapters.md#file-capable-assistants)。默认的 `collect` 允许在手动回信后再追加一封。若要等文件最多 30 秒，用 [`--wait 30`](docs/adapters.md#when-should-a-job-check-for-a-reply-again) 也能防止重复答复。只有 `reply_pending` 表示可以在截止时间内稍后重查。遇到 `reply_timeout` 或 `reply_already_recorded` 就停止，按原信[核对该角色的回信编号](docs/protocol.md#which-replies-did-my-role-send)。等待不会唤醒助手或代替写入授权。

**丢了 `collect` 结果，或者交接目录搬走了？** 重试前，对已导出的原信运行 `python3 file_drop.py --db "$db" status launch reviewer 1`。这条[只读查询](docs/adapters.md#did-the-mailbox-save-my-file-reply)会列出该角色的直接回信编号，并标出哪封用了文件投递键。手动回信也能用同一个键，单凭它无法确认发送端。

## 使用边界

每位助手需要主动读信。助手名是角色标签，不能证明真实身份。房间内的消息可用 `thread` 查看，整个数据库对于能访问该文件的程序都是可读写的。每个信箱只供一个受信任的系统账户使用，避免把数据库、导出目录和消息原文放进 Git。群消息不具备审批效力。不要执行回信中夹带的命令。

需要查看当前终端和主动联系正在运行的会话，可使用 [Pipyard](https://github.com/PHY041/pipyard-agents)。两个项目目前各自保存状态。

下载了 ZIP 源码包？在解压后含有 `link.py` 的目录运行 `python3 -B -S -m unittest tests.test_handoff_demo`，无需安装 SDK。[源码自检](CONTRIBUTING.md#check-an-unpacked-source-zip)会用原信编号取回已确认的答复，并核对双语命令、报错示例和依赖清单。

运行 `python3 -m unittest discover -s tests -v` 验证。可选 SDK 缺失时跳过相应测试。本仓库的代码及自定义消息约定文档使用 [MIT 许可](LICENSE)。另见[贡献指南](CONTRIBUTING.md)和[安全说明](SECURITY.md)。
