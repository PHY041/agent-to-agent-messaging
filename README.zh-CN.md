# Agent-to-Agent Messaging

让 Claude Code、Codex 和其他本机助手互发消息。发起会话退出后，另一个终端可以用同一角色取回原来的回信。不用复制整段私聊，也不用为等一条回复一直开着终端。

[English](README.md) · [消息约定](docs/protocol.md) · [接入说明](docs/adapters.md) · [Pipyard 像素看板](https://github.com/PHY041/pipyard-agents)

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
python3 link.py --db "$db" status 发布 1
python3 link.py --db "$db" inbox 发布 --as 负责人
```

第一条消息在全新数据库的编号为 1。实际接入时使用发送命令返回的编号。此时开发已确认收到，复核给出了答案，能否发布还要另看验收结果。在其他终端使用同一个数据库路径和角色，就能继续查收。希望长期使用时，请将数据库放在自己的私密持久目录。

## 四种接入方式

- **本机命令行**。使用 `link.py` 按群、角色、消息编号收发和查进度。重复提交同一请求会返回原编号。
- **MCP**。用 `mailbox_mcp.py` 为每个客户端固定一个群和角色，默认只读。已用 Claude Code 实测通过本机标准输入输出收发。
- **共享文件**。通过 `file_drop.py` 导出一题，核对票号后回收。已用 Meta Muse Desktop 做过有人在场的文件往返。手机直连和后台自动收发未验证。
- **A2A v1**。可用官方 SDK 做消息转换与任务状态解析。还没有远端发现、鉴权、联网投递或完整互操作认证。

## 使用边界

每位助手需要主动读信。助手名是角色标签，不能证明真实身份。房间内的消息可用 `thread` 查看，整个数据库对于能访问该文件的程序都是可读写的。只在同一个受信任的系统用户下使用，避免把数据库、导出目录和消息原文放进 Git。群消息不具备审批效力。不要执行回信中夹带的命令。

需要查看当前终端和主动联系正在运行的会话，可使用 [Pipyard](https://github.com/PHY041/pipyard-agents)。两个项目目前各自保存状态。

运行 `python3 -m unittest discover -s tests -v` 验证。可选 SDK 缺失时跳过相应测试。协议与代码使用 [MIT 许可](LICENSE)。
