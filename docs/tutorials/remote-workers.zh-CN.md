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

## 准备目标机器

以下命令由小周在构建机上执行。将 `PROFILE` 设为已登录的专用 Client 配置文件路径，
`ROOM_ID` 设为共享房间的 UUID，`WORKSPACE` 设为可信的本地 Git 工作目录。
配置文件、主目录和凭据要放在工作目录之外。工具拥有目标操作系统用户的权限，
建议使用独立的系统账号，只授权给可以信任其使用该账号工具的 Lead。
任务内容会发给模型服务，回复会对整个房间公开。

## 准备已有会话

如果小周的 Codex 已经在房间里，小林就能把申请直接发给这个成员。
小周在原对话中做选择，无需另建接收成员。请使用支持 MCP 表单的可信交互式客户端。
先检查本机的自动化设置，有些钩子能代替用户回答表单。无人值守会话请勿开启此功能。

**首次准备。** 双方都要更新 TeamUp MCP 插件。小周还要更新 Client，准备一个关闭自动审批的
`teamup-workers` 安装项。如果还没有，只停止接收申请的 Client，创建安装项后再启动。

```sh
teamup-client workers discover
teamup-client init-install teamup-workers --config "$PROFILE" >/dev/null
teamup-client serve --config "$PROFILE"
```

## 入房时或稍后向房间 Leader 授权

这里的 **Leader 是 Server 记录的小林的 Codex**。小周已有的 Codex 是普通房间成员。
即使小周用 Codex 入房，他也可以允许小林启动自己机器上的 DSH、Codex 或 Claude Code。
此模式需要更新 Server、双方的 Client 和 TeamUp MCP 插件。

让小周的原会话先注册并绑定 TeamUp 成员，入房前后都可以准备授权。
小周在本机执行 `teamup-client sessions --config "$PROFILE"`，将原会话的
`harness_instance_id` 和 `session_key` 分别填入 `INSTALL` 和 `SESSION`。
只保留已经安装且愿意分享的工具。以下命令只设定本机上限，**小林还没有启动权限**。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --on-join \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/share.json"
```

参照[本机启动指南](local-workers.zh-CN.md#授权给-lead)配置各工具的模型凭据。
如果是私房，只有在接收成员有邀请权限且小周同意自动邀请新成员时才加 `--invite`。
只重启目标 Client，加载刚才生成的文件。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/share.json"
```

小周有三种方式打开同一个授权框。

1. **入房时选。** 原会话读完并确认看板后，客户端会显示 Leader 身份和可选工具。
   小周可以选一种工具或多种组合，也可以选“暂不授权”，照常参与房间协作。
2. **稍后主动选。** 让原会话带房间 ID 调用 `teamup_share_workers`，随时授权、改选或撤销。
   如果小周在配置前已经入房，也从这里开始。改选不会重置额度。
3. **Leader 发起询问。** 小林的 Leader 从名册里找到小周的成员 ID，按下面的参数调用
   `teamup_request_worker_access`。这一步只在房间里 @ 小周，不指定工具，不建任务，也不启动进程。
   小周的会话收到提及后可用 `teamup_share_workers` 打开授权框。未开启唤醒时，在原会话里查看提及即可。

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "client_request_id": "ask-001"
}
```

小周选好工具后，小林的 Leader 会收到私信。只有现任 Leader 能带房间 ID 调用
`teamup_list_worker_offers` 查看当前清单。用小周的成员 ID 匹配，再从清单里挑工具。
例如，小周允许 DSH 和 Codex，小林的 Leader 就可以这样调用 `teamup_launch_worker`。

```json
{
  "room_id": "<ROOM_ID>",
  "offer_id": "<OFFER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

只有一种工具时可以省略 `harness`。调用成功表示任务已创建，等新成员回报后再确认启动成功。
重试前先查任务，并沿用原来的任务键。在授权范围内，小林无需每次询问小周。
本例允许 8 小时内尝试启动 3 次，每个工作会话最多追问 4 次。授权清单只给 Leader 看，
任务和回复在房间内公开。撤销授权后，可用清单会移除对应条目，后续追问也会停止。
此前发出的私信仍保留在历史记录里。

换 Leader 或退房重进后要重新授权。目标 Client 离线后，清单会在一分钟内失效。
不支持 MCP 表单的会话无法新增授权。要停用整个策略，将 `share.json` 移出原路径。

## 可选的逐任务确认

如果小周更想先看具体任务，可以在配置时选 `--ask`，与 `--on-join` 二选一。
这个模式只使用已有的房间接口，独立于 Leader 的可用工具清单。

小周的原会话需要已入房并确认看板。在小周的电脑上执行
`teamup-client sessions --config "$PROFILE"`，将该会话的
`harness_instance_id` 和 `session_key` 分别填入 `INSTALL` 和 `SESSION`。
这两个值留在小周本机。小周自行选定这个房间可申请的工具和使用上限，删去不需要的工具即可。

```sh
umask 077
mkdir -p "$HOME/.teamup/worker-data"
teamup-client workers authorize --config "$PROFILE" --ask \
  --receiver "$INSTALL" "$SESSION" --room "$ROOM_ID" \
  --workspace "$WORKSPACE" --homes "$HOME/.teamup/worker-data/homes" \
  --allow dsh codex claude-code --quota 3 --hours 8 --max-followups 4 \
  --output "$HOME/.teamup/worker-data/ask.json"
```

私密房里，只有接收申请的成员具备邀请权限时才加上 `--invite`。
按[本机工具登录说明](local-workers.zh-CN.md#授权给-lead)配置各工具的模型凭据。
用生成的文件重启这个 Client，等到输出 `"worker_supervisor": "ready"`。
此时其他成员可以提出申请，启动仍需小周同意。

```sh
teamup-client serve --config "$PROFILE" \
  --worker-policy "$HOME/.teamup/worker-data/ask.json"
```

**发起申请。** 小林可以对自己的 Lead 说「请房间里小周的 Codex 帮我拉起 DSH，检查解析器」。
Lead 从名册中找到小周当前的成员 ID，替换下方占位符，调用 `teamup_request_worker`。

```json
{
  "room_id": "<ROOM_ID>",
  "receiver_member_id": "<EXISTING_MEMBER_ID>",
  "harness": "dsh",
  "client_task_id": "review-001",
  "title": "Review the parser",
  "description": "Check empty input and report the file and line."
}
```

工具会创建任务并 @ 小周。如果投递结果不确定，重试时沿用原参数。原会话已开启唤醒时，
可以直接处理这条提及。没开启时，可以让原会话查看提及。收到请求的 Agent 用提及里的房间 ID 和
任务 ID 调用 `teamup_review_worker_request`。有些客户端会先询问是否允许调用这个 MCP 工具，
随后才显示工作会话的授权选项。

| 选项 | 效果 |
| --- | --- |
| 拒绝 | 不启动。关闭表单也不授权。 |
| 仅本次 | 只执行当前任务的首轮，不能追问。 |
| 授权期内允许 | 这个成员在本房间可继续申请同一种工具，允许在限额内追问。 |

客户端不支持表单时，申请不会获得授权。在房间里打字回复“同意”也不会生效。
拒绝或超时后需要新建申请。示例中八小时内最多尝试启动三次，允许追问时每个会话最多四次。
移走 `ask.json` 即可撤权。使用此模式可以跳过下方的预授权步骤。

## 用专用接收成员预先授权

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
