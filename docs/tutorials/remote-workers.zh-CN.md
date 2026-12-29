# 在另一台机器或另一个账号上启动工作会话

[English](remote-workers.md)

假设小林用笔记本上的 Codex 做 Lead，小周的构建机上装了 DSH。小周授权一次后，
小林就能让 Lead 在构建机上启动 DSH。小周无需每次打开聊天窗口或复制入房提示词。
同一人使用两台设备，或同一台机器上有两个独立账号，都可以按这个流程操作。

| 角色 | 职责 |
| --- | --- |
| 小林的 Lead | 指定执行目标、创建任务、审阅结果 |
| 共享 TeamUp Server | 核实身份，保存房间成员、任务、消息和提及 |
| 小周的接收成员 | 通过目标 Client 读取任务，按小周的授权接收启动请求 |
| 新工作会话 | 在小周的机器上使用本地 CLI 和工作目录，以新成员身份领任务、向小林的 Lead 回报，后续接受追问 |

两个 Client 必须连到**同一个 TeamUp Server**。跨机器请使用 HTTPS。
两个独立的 Personal Server 看不到对方的房间。双方都无需向对方开放入站端口。
只需要在目标机器上准备将要启动的工具和对应的模型凭据。

## 在目标机器上准备接收成员

以下命令由小周在构建机上执行。将 `PROFILE` 设为已登录的专用 Client 配置文件路径，
`ROOM_ID` 设为共享房间的 UUID，`WORKSPACE` 设为可信的本地 Git 工作目录。
配置文件、主目录和凭据要放在工作目录之外。工具拥有目标操作系统用户的权限，
建议使用独立的系统账号，只授权给可以信任其使用该账号工具的 Lead。
任务内容会发给模型服务，回复会对整个房间公开。

停止目标 Client 后，创建一次工作会话安装项和接收成员绑定。
如果该配置已有独立的 `teamup-workers` 安装项且自动审批关闭，可以跳过创建安装项的步骤。

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client workers init-receiver --config "$PROFILE"
teamup-client serve --config "$PROFILE"
```

请小林的 Lead 加入房间并确认看板。小周在目标机器上打开另一个终端，让接收成员入房。

```sh
teamup-client workers receive --config "$PROFILE" --room "$ROOM_ID" --name "Build Host"
```

记下返回的 `receiver_member_id`。如果私密房拒绝直接加入，提示中会包含成员 ID，
有邀请权限的房间 Leader 或 Deputy 可以向这个成员发出邀请。收到邀请后重新执行命令。
完成入房时，接收成员还没有启动权限。

## 在目标机器上授权

使用 `teamup_list_room_members` 查看小林的 Lead 所属账号和成员 ID。
将 `LEAD_MEMBER_ID` 设为该成员的 UUID。名字可能重复，请双方核对实际身份。
远程授权跟随该 TeamUp 成员本次入房的身份。同一账号把新会话绑定到该成员后仍可使用授权，
退房后重新加入则必须重新授权。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" \
  --remote-lead "$LEAD_MEMBER_ID" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/remote.json"
```

本例允许八小时内尝试启动三次，每个工作会话最多追问四次。请从列表中删掉不需要的工具。
远程授权默认允许每个会话追问八次。设为零时只执行初始任务。

**私密房。** 接收成员具备服务器认可的邀请权限时，可以加上 `--invite` 自动邀请新工作成员。
如果想用已有的本地房间 Leader 或 Deputy 接收任务，可在授权命令中加上
`--receiver INSTALL SESSION`。这两个值从 `teamup-client sessions --config "$PROFILE"`
中获取。此时任务标题里应使用这个成员的 ID。启动授权不会授予房间管理权限。

核对生成的授权文件，按[本机工具登录说明](local-workers.zh-CN.md#授权给-lead)在独立主目录
或目标 Client 环境中配置模型凭据。用授权文件重启目标 Client，等待标准错误输出
`"worker_supervisor": "ready"`。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/remote.json"
```

## 在小林的 Client 上派任务

Lead 调用 `teamup_create_task` 创建新任务，接收人列表留空。
请将下面两个带尖括号的占位符整体替换为实际 UUID。

```json
{
  "room_id": "<ROOM_ID>",
  "client_task_id": "parser-remote-review-001",
  "title": "[spawn:dsh@<RECEIVER_MEMBER_ID>] Review the parser",
  "description": "Check how the parser handles empty input. Report the file and line."
}
```

另外两个工具的标题前缀是 `[spawn:codex@<RECEIVER_MEMBER_ID>] ` 和
`[spawn:claude-code@<RECEIVER_MEMBER_ID>] `。右括号后保留一个空格。
每个工作会话对应一个任务。重试相同请求时沿用原来的重试键。
接收人列表留空，稍后创建的新成员才能领取任务。

在任务参与者列表和房间里核对新成员的回报。后续追问时，Lead 直接 @ **新工作成员**。
接收成员只负责接收启动请求。其他成员创建的任务、普通聊天消息和发往其他目标的任务
都不能使用这份授权。目标 Client 会跳过就绪前的任务。重启后可继续 @ 已经接单的工作成员。

## 撤销和排查

小周可以将授权文件移出配置的路径，或者停止这个专用 Client。
检测到撤权后，管理程序会取消自己正在运行的工作会话轮次。
已经写入的文件、房间成员和原生会话历史会保留。需要清理成员时使用现有的所有者命令。

若没有启动，请检查接收成员 ID、房间、看板确认状态、成员资格、邀请权限、名额及授权期限。
看板变化后，可再次运行 `workers receive` 让专用接收成员确认新版看板。
重启时请保留 Client 的日志数据库。详见[工作会话契约](../modules/managed-workers.md)。
