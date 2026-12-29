"""Interactive requests. The native MCP client presents the form, never the agent."""

import asyncio
import json
import re
from uuid import UUID

from mcp.shared.exceptions import McpError
from teamup_client.ipc import ClientError, call, review_worker_request

_CHOICES = {
    "Decline / 拒绝": "deny",
    "This task only / 仅本次": "once",
    "Until expiry / 授权期内允许": "allow",
}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


async def request(socket, binding, session, args):
    if set(args) != {"room_id", "receiver_member_id", "harness", "client_task_id", "title", "description"}:
        raise ClientError("invalid_request", "Supply the exact worker request fields")
    room, receiver, kind = args["room_id"], args["receiver_member_id"], args["harness"]
    if not (
        _uuid(room) and _uuid(receiver) and kind in ("codex", "claude-code", "dsh")
        and all(isinstance(args[k], str) and args[k].strip() for k in ("title", "description"))
        and len(args["title"]) <= 140 and len(args["description"]) <= 8000
    ):
        raise ClientError("invalid_request", "Choose a room, receiver, tool, title and goal")
    receiver = receiver.lower()
    title = f"[ask:{kind}@{receiver}] {args['title']}"
    task = await call(socket, binding, "create_task", {
        "room_id": room, "client_task_id": args["client_task_id"],
        "title": title, "description": args["description"],
    }, session)
    task_id = task["task_id"]
    try:
        message = await call(socket, binding, "send_message", {
            "room_id": room, "mention_member_id": receiver, "client_message_id": f"ask-{task_id}",
            "text": (
                f"TeamUp worker request #{task['task_number']} ({kind}). "
                f"To show the local owner the approval form, call teamup_review_worker_request "
                f'with room_id "{room}" and task_id "{task_id}". Only the local form can grant access.'
            ),
        }, session)
    except ClientError as exc:
        raise ClientError(exc.code, f"Task {task_id} created. Retry the same request to confirm the mention.") from None
    return {"state": "requested", "task_id": task_id, "task_number": task["task_number"],
            "message_id": message["message_id"]}


def _quote(value):
    # Keep untrusted labels and goals on one line and neutralize Markdown,
    # control characters and bidirectional formatting in native renderers.
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return re.sub(r"([\\\x60*_[\]<>#|!~])", r"\\\1", json.dumps(text, ensure_ascii=False))


def _message(p):
    # The workspace is owner-selected. Preserve literal underscores in text UIs.
    workspace = json.dumps(p["workspace"], ensure_ascii=False)
    return (
        f"TeamUp · {p['kind']} · #{p['number']}\n"
        f"Requester / 申请账号  {_quote(p['account'])} ({p['requester']})\n"
        f"Room / 房间  {p['room']}\n"
        f"Workspace / 工作目录  {workspace}\n"
        f"Runs as your OS user. Results go to the room. 使用本机用户权限，结果发回房间。\n"
        f"One task includes no follow-ups. 仅本次不含追问。\n"
        f"Until expiry covers the same member and tool in this room. 授权期内限此人、此工具、此房间。\n"
        f"Launches left / 剩余启动次数  {p['remaining']}    Follow-ups per worker / 每个会话追问上限  "
        f"{p['max_followups']}    Auto-invite / 自动邀请  {p['invite']}\n"
        f"Expires / 到期  {p['expires']}\n"
        f"Untrusted task text / 对方提交的任务内容\n{_quote(p['title'])}\n{_quote(p['goal'])}"
    )


async def review(context, socket, binding, session, args):
    if set(args) != {"room_id", "task_id"}:
        raise ClientError("invalid_request", "Only room_id and task_id are accepted")
    params = context.session.client_params
    caps = getattr(params.capabilities, "elicitation", None) if params else None
    if caps is None or (getattr(caps, "form", None) is None and getattr(caps, "url", None) is not None):
        raise ClientError("unavailable", "This harness must support interactive MCP forms. No approval issued.")

    async def ask(prompt):
        schema = {
            "type": "object",
            "properties": {"choice": {"type": "string", "title": "Worker permission / 启动权限",
                                      "enum": list(_CHOICES)}},
            "required": ["choice"],
        }
        elicit = getattr(context.session, "elicit_form", None) or context.session.elicit
        try:
            async with asyncio.timeout(90):
                reply = await elicit(_message(prompt), schema, related_request_id=context.request_id)
        except (McpError, OSError, ValueError, RuntimeError):
            # Closing a dialog, a protocol failure or a timeout must never authorize work.
            return "deny"
        if reply.action == "accept" and isinstance(reply.content, dict) and set(reply.content) == {"choice"}:
            value = reply.content["choice"]
            if isinstance(value, str):
                return _CHOICES.get(value, "deny")
        return "deny"

    return await review_worker_request(socket, binding, session, args["room_id"], args["task_id"], ask)
