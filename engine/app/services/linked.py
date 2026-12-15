"""Linked sessions: the user's own Claude Code, Codex or other tool, seen in Pantheon.

The user works in their own tool as usual. Pantheon is where they see that work, next to
their organizations'. Each folder they work in is an organization named after it, and each
tool working there (Claude Code, Codex, ...) is an agent of kind ``linked`` in it: Claude
Code and Codex in one project are two agents of one organization, and another project is
another organization. A session's work is its agent's turns and tool calls, so the office,
Sessions, Activity, chat and stats show it like any agent's work.

How the work reaches Pantheon:
- Pantheon's MCP server (app/mcplink.py), added to the tool, is all a tool needs. It starts
  with each session, follows Claude Code's or Codex's transcript and posts what happens
  (``events``): a prompt starts a turn, tool calls are recorded as they start and end, the
  to-do list is the agent's checklist, and the reply ends the turn with the tokens it took.
  Any other MCP client shows up too, with what it reports through the tools.
- Optionally, Claude Code's hooks post each step (``hook``). They let a message from
  Pantheon reach a reply in progress; a session with hooks isn't followed twice.
- The MCP tools: open Pantheon on the session, report progress, set the plan, read what the
  user wrote to it from Pantheon, ask the user in Pantheon's Inbox and wait for the answer,
  and see Pantheon's own work. Also over HTTP at /mcp.

Messages to a linked session (from the user or a colleague) wait for its next step:
``pantheon_messages`` (or any Pantheon tool's answer) hands them over, and with hooks a
reply about to end goes on to deal with them first.

Nothing here runs the user's tool: the runtime never takes turns for a linked agent
(kinds.PASSIVE).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, update

from app.core.db import SessionLocal
from app.core.ids import new_id
from app.events import bus
from app.models import Agent, Delivery, Message, Org, Task, Turn, UserInboxItem
from app.services import comms
from app.services.comms import USER, Sender

log = logging.getLogger(__name__)

# An organization's settings key: the folder it is for (folder_key).
FOLDER_SETTING = "linkedFolder"
NO_FOLDER = "Your tools"  # for a tool that doesn't say where it works
LABELS = {"claude-code": "Claude Code", "codex": "Codex"}
TOOL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# Kept of a tool's input and output, per call.
MAX_OUTPUT = 20_000
# Read of a transcript per turn, at most (from where the turn started).
MAX_TRANSCRIPT = 32 * 1024 * 1024
ASK_POLL_S = 2.0
# A session's MCP server checks in at least this often (app/mcplink.py HEARTBEAT_S); quiet
# for longer, it's gone (its tool ended it without a word), and Pantheon reads the rest of
# the session's transcript itself.
GONE_S = 30.0
SWEEP_S = 10.0
ASK_MAX_MIN = 60

STEER_NOTE = ("Your user wrote to you from Pantheon (the app where they watch this "
              "session's work). Take it into account now:")


class LinkedError(ValueError):
    pass


def label(tool: str) -> str:
    return LABELS.get(tool) or tool.replace("-", " ").title()


def check_tool(tool: str) -> str:
    tool = (tool or "").strip().lower()
    if not TOOL_ID.match(tool):
        raise LinkedError("tool must be a short id such as claude-code or codex")
    return tool


def folder_key(folder: str) -> str:
    """One spelling per folder: forward slashes, no trailing slash, and a Windows path
    compared without case."""
    f = (folder or "").strip().replace("\\", "/")
    f = f.rstrip("/") or f
    return f.lower() if re.match(r"^[A-Za-z]:", f) else f


# --- the session's agent --------------------------------------------------------------


async def folder_org(key: str) -> Org:
    """The organization for this folder: found, or made (named after the folder) the first
    time a tool works there. Callers hold _agent_lock."""
    from app.services import orgs

    async with SessionLocal() as session:
        rows = list((await session.execute(select(Org))).scalars())
    org = next((o for o in rows if (o.settings or {}).get(FOLDER_SETTING) == key), None)
    if org is not None:
        return org
    path = Path(key)
    base = path.name or NO_FOLDER
    taken = {o.name.lower() for o in rows}
    name = base
    if name.lower() in taken and path.name and path.parent.name:
        name = f"{base} ({path.parent.name})"  # another "app": say whose
    n = 2
    while name.lower() in taken:
        name, n = f"{base} ({n})", n + 1
    about = (f"Your own tools working in {key}: each tool here (Claude Code, Codex, ...) is "
             "an agent, and its sessions are that agent's work." if path.name else
             "Sessions of tools that didn't say which folder they work in.")
    return await orgs.create_org(name, about, settings_={FOLDER_SETTING: key})


_agent_lock = asyncio.Lock()


async def agent_for(tool: str, folder: str, session_id: str = "",
                    transcript: str = "") -> tuple[Agent, Org]:
    """The agent for this tool in this folder: found, or made on the first step."""
    from app.services import orgs

    tool = check_tool(tool)
    key = folder_key(folder)
    async with _agent_lock:  # two first steps at once make one organization and agent
        org = await folder_org(key)
        async with SessionLocal() as session:
            rows = list((await session.execute(select(Agent).where(
                Agent.org_id == org.id, Agent.kind == "linked"))).scalars())
        agent = next((a for a in rows if (a.runner or {}).get("tool") == tool), None)
        if agent is None:
            base = label(tool)
            taken = {a.name.lower() for a in rows}
            name, n = base, 2
            while name.lower() in taken:
                name, n = f"{base} ({n})", n + 1
            agent = await orgs.create_agent(org.id, {
                "name": name, "role": f"{label(tool)} in {folder or key}", "kind": "linked",
                "runner": {"tool": tool, "folder": key}, "tools": [],
                "persona": f"Your own {label(tool)} session, linked to Pantheon."})
    seen = {"session_id": session_id, "transcript": transcript} if session_id else {}
    if seen and any((agent.runner or {}).get(k) != v for k, v in seen.items()):
        async with SessionLocal() as session:
            a = await session.get(Agent, agent.id)
            if a is not None:
                a.runner = {**(a.runner or {}), **seen}
                await session.commit()
                agent = a
    return agent, org


async def recent_agent(tool: str) -> tuple[Agent, Org] | None:
    """The tool's most recently busy session: for a caller that doesn't say its folder."""
    async with SessionLocal() as session:
        rows = list((await session.execute(select(Agent).where(Agent.kind == "linked")
                                           .order_by(Agent.updated_at.desc()))).scalars())
        agent = next((a for a in rows if (a.runner or {}).get("tool") == tool), None)
        org = await session.get(Org, agent.org_id) if agent else None
    return (agent, org) if agent and org else None


# --- turns ------------------------------------------------------------------------------


@dataclass
class _Open:
    """A turn in progress: the session is working on a prompt."""

    turn_id: str
    live: Any  # app.agents.external.Live
    transcript: str = ""
    offset: int = 0  # the transcript's size when the turn started
    usage: dict[str, tuple[int, int]] = field(default_factory=dict)  # per model reply
    last_text: str = ""  # what it last said: the reply, if the turn ends without one


_open: dict[str, _Open] = {}  # agent id -> its turn in progress
_hooked: set[str] = set()  # sessions whose hooks report them (so not their transcript too)


@dataclass
class _Feed:
    """A session followed by its MCP server: where in its transcript the server got to."""

    tool: str
    transcript: str
    offset: int
    seen: float


_feeds: dict[str, _Feed] = {}  # agent id -> its session's feed
_locks: dict[str, asyncio.Lock] = {}


def _lock(agent_id: str) -> asyncio.Lock:
    return _locks.setdefault(agent_id, asyncio.Lock())


async def _status(agent: Agent, status: str, detail: str) -> None:
    async with SessionLocal() as session:
        await session.execute(update(Agent).where(Agent.id == agent.id).values(
            runtime_status=status, runtime_detail=detail[:2000]))
        await session.commit()
    agent.runtime_status = status
    await bus.publish("agent.status", {"status": status, "detail": detail[:500]},
                      org_id=agent.org_id, agent_id=agent.id)


def _size(path: str) -> int:
    try:
        return Path(path).stat().st_size if path else 0
    except OSError:
        return 0


async def _start(agent: Agent, org: Org, prompt: str, transcript: str = "",
                 trigger: list[str] | None = None) -> _Open:
    """A new turn; one still open (the user interrupted it) ends as stopped."""
    from app.agents import external
    from app.agents.runtime import runtime

    await _end(agent, org, None)
    turn_id = new_id("trn")
    async with SessionLocal() as session:
        session.add(Turn(id=turn_id, org_id=org.id, agent_id=agent.id,
                         trigger_message_ids=list(trigger or [])))
        await session.commit()
    live = external.Live(runtime=runtime, agent=agent, org=org, turn_id=turn_id, direct=[])
    opened = _Open(turn_id, live, transcript, _size(transcript))
    _open[agent.id] = opened
    await bus.publish("turn.started", {"turnId": turn_id, "messageIds": list(trigger or [])},
                      org_id=org.id, agent_id=agent.id)
    await _status(agent, "working", prompt.strip().splitlines()[0][:200] if prompt.strip()
                  else f"{label((agent.runner or {}).get('tool', ''))} is working")
    return opened


async def _current(agent: Agent, org: Org, transcript: str = "") -> _Open:
    """The turn in progress, or one started now (hooks that came after Pantheon started,
    or a tool that doesn't say when a prompt begins)."""
    return _open.get(agent.id) or await _start(agent, org, "", transcript)


async def _end(agent: Agent, org: Org, reply: str | None, stopped: bool = False) -> None:
    """Close the turn in progress: completed with the reply (or what it last said), or
    stopped when it said nothing or the user interrupted it."""
    opened = _open.pop(agent.id, None)
    if opened is None:
        return
    for call_id in list(opened.live.calls):  # calls that never reported back
        await opened.live.tool_finished(call_id, False, "(no result: the turn ended)")
    tokens_in, tokens_out, last_text = _transcript_turn(opened.transcript, opened.offset)
    tokens_in += sum(i for i, _ in opened.usage.values())
    tokens_out += sum(o for _, o in opened.usage.values())
    if stopped:
        reply = None
    elif not reply:
        reply = last_text or opened.last_text or reply
    if tokens_in or tokens_out:
        await opened.live.usage(tokens_in, tokens_out)
    done = reply is not None
    if reply:
        try:
            await comms.send_direct(org.id, Sender("agent", agent.id, turn_id=opened.turn_id),
                                    USER, reply, deliver=False)
        except comms.CommsError:
            log.exception("recording %s's reply failed", agent.name)
    async with SessionLocal() as session:
        await session.execute(update(Turn).where(Turn.id == opened.turn_id).values(
            status="completed" if done else "stopped", summary=(reply or "")[:8000],
            ended_at=func.now()))
        await session.commit()
    if done:
        await bus.publish("turn.completed", {"turnId": opened.turn_id,
                                             "summary": (reply or "")[:2000]},
                          org_id=org.id, agent_id=agent.id)
    else:
        await bus.publish("turn.stopped", {"turnId": opened.turn_id}, org_id=org.id,
                          agent_id=agent.id)


def _transcript_turn(path: str, offset: int) -> tuple[int, int, str]:
    """Tokens a turn took and its last reply text, from a Claude Code transcript (JSON
    lines) after ``offset``. Each reply's usage is counted once (one line per block)."""
    if not path:
        return 0, 0, ""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(MAX_TRANSCRIPT)
    except OSError:
        return 0, 0, ""
    usage: dict[str, tuple[int, int]] = {}
    last = ""
    for line in data.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        if entry.get("type") != "assistant" or not isinstance(msg, dict):
            continue
        u = msg.get("usage") or {}
        if isinstance(u, dict) and msg.get("id"):
            usage[msg["id"]] = (
                int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                + int(u.get("cache_creation_input_tokens") or 0),
                int(u.get("output_tokens") or 0))
        text = "".join(b.get("text", "") for b in msg.get("content") or []
                       if isinstance(b, dict) and b.get("type") == "text").strip()
        if text:
            last = text
    return sum(i for i, _ in usage.values()), sum(o for _, o in usage.values()), last


def _text(value: Any, limit: int = MAX_OUTPUT) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        blocks = value.get("content") if isinstance(value, dict) else value
        if isinstance(blocks, list):
            # An MCP tool's result (or one with content): its text blocks.
            parts = [b.get("text", "") for b in blocks
                     if isinstance(b, dict) and b.get("type") == "text"]
            if any(parts):
                value = "\n".join(parts)
        if isinstance(value, dict) and "stdout" in value:  # a shell command's
            value = "\n".join(str(value.get(k) or "") for k in ("stdout", "stderr")).strip()
        if not isinstance(value, str):
            try:
                value = json.dumps(value, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                value = str(value)
    return value if len(value) <= limit else value[:limit] + "\n… (cut)"


def _args(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {k: (_text(v, 4000) if isinstance(v, str) else v) for k, v in value.items()}
    return {"input": _text(value, 4000)}


# --- messages to the session -----------------------------------------------------------


async def take_messages(agent: Agent, turn_id: str | None = None) -> list[dict[str, Any]]:
    """What's waiting for the session (from the user or colleagues), oldest first; taken
    now, so it's handed over once."""
    async with SessionLocal() as session:
        rows = list((await session.execute(
            select(Delivery, Message).join(Message, Message.id == Delivery.message_id).where(
                Delivery.agent_id == agent.id, Delivery.status == "pending")
            .order_by(Message.created_at))).all())
        if not rows:
            return []
        await session.execute(update(Delivery).where(
            Delivery.id.in_([d.id for d, _ in rows])).values(
            status="done", turn_id=turn_id, lease_until=None))
        names = {a.id: a.name for a in (await session.execute(select(Agent).where(
            Agent.org_id == agent.org_id))).scalars()}
        await session.commit()
    out = []
    for _, m in rows:
        who = "The user" if m.sender_type == "user" else names.get(m.sender_id, "Pantheon")
        out.append({"from": who, "at": m.created_at.isoformat() if m.created_at else "",
                    "text": m.content, "id": m.id})
    if turn_id:
        await bus.publish("agent.steered", {"turnId": turn_id,
                                            "messageIds": [m["id"] for m in out]},
                          org_id=agent.org_id, agent_id=agent.id)
    return out


def _as_text(msgs: list[dict[str, Any]]) -> str:
    return "\n\n".join(f"{m['from']}: {m['text']}" for m in msgs)


def _steer(msgs: list[dict[str, Any]]) -> str:
    return f"{STEER_NOTE}\n\n{_as_text(msgs)}" if msgs else ""


# --- Claude Code hooks -----------------------------------------------------------------


async def hook(tool: str, payload: dict[str, Any]) -> dict[str, Any]:
    """One Claude Code hook (or a tool that posts the same shape). Returns what Claude Code
    reads back: messages for the session as context, or a reason to keep going."""
    tool = check_tool(tool)
    event = str(payload.get("hook_event_name") or "")
    folder = str(payload.get("cwd") or "")
    session_id = str(payload.get("session_id") or "")
    transcript = str(payload.get("transcript_path") or "")
    agent, org = await agent_for(tool, folder, session_id, transcript)
    if session_id:
        _hooked.add(session_id)
    async with _lock(agent.id):
        return await _on_hook(agent, org, event, payload, transcript)


def _context(event: str, text: str) -> dict[str, Any]:
    if not text:
        return {}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


async def _on_hook(agent: Agent, org: Org, event: str, p: dict[str, Any],
                   transcript: str) -> dict[str, Any]:
    if event == "SessionStart":
        await _status(agent, "idle", f"session started ({p.get('source') or 'new'})")
        return _context(event, _steer(await take_messages(agent)))
    if event == "UserPromptSubmit":
        prompt = str(p.get("prompt") or "")
        trigger: list[str] = []
        if prompt.strip():
            msg = await comms.send_direct(org.id, Sender.user(), agent.id, prompt,
                                          deliver=False)
            trigger = [msg.id]
        opened = await _start(agent, org, prompt, transcript, trigger)
        return _context(event, _steer(await take_messages(agent, opened.turn_id)))
    if event == "PreToolUse":
        opened = await _current(agent, org, transcript)
        await opened.live.tool_started(str(p.get("tool_use_id") or new_id("call")),
                                       str(p.get("tool_name") or "tool"),
                                       _args(p.get("tool_input")))
        return {}
    if event in ("PostToolUse", "PostToolUseFailure"):
        opened = await _current(agent, org, transcript)
        call_id = str(p.get("tool_use_id") or "")
        name = str(p.get("tool_name") or "tool")
        if call_id not in opened.live.calls:  # its start came before Pantheon was there
            call_id = call_id or new_id("call")
            await opened.live.tool_started(call_id, name, _args(p.get("tool_input")))
        failed = event == "PostToolUseFailure"
        out = p.get("error") if failed else p.get("tool_response")
        await opened.live.tool_finished(call_id, not failed, _text(out))
        if name == "TodoWrite" and isinstance(p.get("tool_input"), dict):
            await set_plan(agent, p["tool_input"].get("todos") or [])
        return _context(event, _steer(await take_messages(agent, opened.turn_id)))
    if event == "Notification":
        text = str(p.get("message") or "needs you")
        await _status(agent, "working", f"waiting for you in {label(_tool(agent))}: {text}")
        return {}
    if event == "Stop":
        opened = _open.get(agent.id)
        msgs = await take_messages(agent, opened.turn_id if opened else None)
        if msgs:  # the user wrote while it worked: it deals with that before it stops
            return {"decision": "block", "reason": _steer(msgs)}
        reply = p.get("last_assistant_message")
        await _end(agent, org, str(reply) if isinstance(reply, str) else None)
        if agent.id not in _open:
            await _status(agent, "idle", "waiting for your next prompt")
        return {}
    if event in ("StopFailure",):
        await _end(agent, org, None)
        await _status(agent, "idle", f"stopped: {_text(p.get('error'), 300) or 'an error'}")
        return {}
    if event == "SessionEnd":
        await _end(agent, org, None)
        await _status(agent, "idle", f"session ended ({p.get('reason') or 'closed'})")
        return {}
    if event in ("SubagentStart", "SubagentStop", "PreCompact"):
        what = {"SubagentStart": "started a subagent", "SubagentStop": "a subagent finished",
                "PreCompact": "compacting its context"}[event]
        if agent.id in _open:
            await _open[agent.id].live.status(what)
        return {}
    return {}


def _tool(agent: Agent) -> str:
    return str((agent.runner or {}).get("tool") or "")


# --- what the MCP server sees of a session ------------------------------------------------


async def events(tool: str, folder: str, session_id: str, items: list[Any],
                 transcript: str = "", offset: int | None = None) -> None:
    """What happened in a session, from its transcript (app/mcplink.py), in order, and how
    far into the transcript that is. An empty list says the session is still there."""
    agent, org = await agent_for(tool, folder)
    if session_id in _hooked:
        return  # its hooks tell us already
    async with _lock(agent.id):
        if not items and agent.id not in _open and agent.id not in _feeds:
            await _status(agent, "idle", f"{label(tool)} session open")
        for ev in items[:500]:
            if isinstance(ev, dict):
                await _on_event(agent, org, ev)
        if any(isinstance(ev, dict) and ev.get("kind") == "closed" for ev in items):
            _feeds.pop(agent.id, None)
        elif transcript and offset is not None:
            _feeds[agent.id] = _Feed(tool, transcript, int(offset), time.monotonic())
        else:
            _feeds.pop(agent.id, None)


def _rest_of(feed: _Feed) -> list[dict[str, Any]]:
    """What the session's transcript says after where its MCP server got to."""
    from app import mcplink

    reader_type = mcplink.READERS.get(feed.tool)
    if reader_type is None:
        return []
    reader = reader_type()
    try:
        with open(feed.transcript, "rb") as f:
            f.seek(feed.offset)
            data = f.read(MAX_TRANSCRIPT)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.extend(reader.events(entry))
    return out


async def sweep(now: float | None = None) -> None:
    """Sessions whose MCP server went quiet: catch up from the transcript, then close."""
    now = time.monotonic() if now is None else now
    for agent_id, feed in list(_feeds.items()):
        if now - feed.seen < GONE_S:
            continue
        _feeds.pop(agent_id, None)
        async with SessionLocal() as session:
            agent = await session.get(Agent, agent_id)
            org = await session.get(Org, agent.org_id) if agent else None
        if agent is None or org is None:
            continue
        async with _lock(agent_id):
            for ev in [*_rest_of(feed), {"kind": "closed"}]:
                await _on_event(agent, org, ev)


_sweeper: asyncio.Task[None] | None = None


async def start() -> None:
    """Close what the last run of the engine left open (its sessions' turns were in memory),
    then keep watching for sessions that went quiet."""
    global _sweeper

    async with SessionLocal() as session:
        linked_ids = select(Agent.id).where(Agent.kind == "linked")
        await session.execute(update(Turn).where(
            Turn.agent_id.in_(linked_ids), Turn.status == "running").values(
            status="stopped", ended_at=func.now()))
        await session.execute(update(Agent).where(Agent.kind == "linked").values(
            runtime_status="idle", runtime_detail=""))
        await session.commit()

    async def loop() -> None:
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                await sweep()
            except Exception:  # noqa: BLE001 - try again next time
                log.exception("checking linked sessions failed")

    _sweeper = asyncio.create_task(loop(), name="linked-sweep")


async def stop() -> None:
    global _sweeper
    if _sweeper is not None:
        _sweeper.cancel()
        await asyncio.gather(_sweeper, return_exceptions=True)
        _sweeper = None


async def _on_event(agent: Agent, org: Org, ev: dict[str, Any]) -> None:
    kind = ev.get("kind")
    opened = _open.get(agent.id)
    if kind == "prompt":
        text = str(ev.get("text") or "")[:MAX_OUTPUT]
        msg = await comms.send_direct(org.id, Sender.user(), agent.id, text, deliver=False)
        await _start(agent, org, text, trigger=[msg.id])
    elif kind == "tool":
        opened = opened or await _current(agent, org)
        name = str(ev.get("name") or "tool")
        await opened.live.tool_started(str(ev.get("id") or new_id("call")), name,
                                       _args(ev.get("input")))
        given = ev.get("input") if isinstance(ev.get("input"), dict) else {}
        if name in ("TodoWrite", "update_plan"):
            await set_plan(agent, given.get("todos") or given.get("plan") or [])
    elif kind == "result":
        call_id = str(ev.get("id") or "")
        if opened is not None and call_id in opened.live.calls:
            await opened.live.tool_finished(call_id, bool(ev.get("ok", True)),
                                            _text(ev.get("output")))
    elif kind == "note":
        if opened is not None:
            opened.last_text = str(ev.get("text") or "")[:MAX_OUTPUT]
    elif kind == "usage":
        if opened is not None:
            opened.usage[str(ev.get("id") or new_id("u"))] = (
                int(ev.get("in") or 0), int(ev.get("out") or 0))
    elif kind in ("reply", "end"):
        if opened is not None:
            await _end(agent, org, str(ev.get("text") or "") or None)
            await _status(agent, "idle", "waiting for your next prompt")
    elif kind == "stopped":
        if opened is not None:
            await _end(agent, org, None, stopped=True)
            await _status(agent, "idle", "you stopped it")
    elif kind == "closed":
        await _end(agent, org, None)
        await _status(agent, "idle", "session ended")


# --- what a session can do through Pantheon's MCP server --------------------------------

TOOLS: list[dict[str, Any]] = [
    {"name": "pantheon_open",
     "description": "Open Pantheon on this session, starting the app if it isn't running. "
                    "Use when the user asks to open, show or see Pantheon.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "pantheon_messages",
     "description": "Read what the user (or a Pantheon agent) wrote to this session from "
                    "Pantheon since you last looked. Check it between steps of long work.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "pantheon_report",
     "description": "Tell the user, in Pantheon, how the work is going: one or two plain "
                    "sentences on what's done and what's next. Use it at milestones of long "
                    "work, not after every step.",
     "parameters": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "What's done and what's next."}},
         "required": ["summary"]}},
    {"name": "pantheon_plan",
     "description": "Show your plan in Pantheon as this session's checklist (replaces the "
                    "last one). Each step: text, and status pending, in_progress or done.",
     "parameters": {"type": "object", "properties": {"steps": {"type": "array", "items": {
         "type": "object", "properties": {
             "text": {"type": "string"},
             "status": {"type": "string", "enum": ["pending", "in_progress", "done"]}},
         "required": ["text"]}}}, "required": ["steps"]}},
    {"name": "pantheon_ask",
     "description": "Ask the user a question in Pantheon's Inbox and wait for the answer "
                    "(they may be away from this terminal). Returns their answer, or says "
                    "none came in time.",
     "parameters": {"type": "object", "properties": {
         "question": {"type": "string"},
         "wait_minutes": {"type": "number", "description": "How long to wait, 1-60 "
                                                           "(default 10)."}},
         "required": ["question"]}},
    {"name": "pantheon_status",
     "description": "What's happening in Pantheon: each organization's agents at work, open "
                    "tasks, and what waits for the user.",
     "parameters": {"type": "object", "properties": {}}},
]


async def call(tool: str, folder: str, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """One MCP tool call from a linked session. (ok, text)."""
    tool = check_tool(tool)
    if folder:
        agent, org = await agent_for(tool, folder)
    else:
        found = await recent_agent(tool)
        agent, org = found if found else await agent_for(tool, "")
    args = args if isinstance(args, dict) else {}
    if name == "pantheon_open":  # where this session is in Pantheon (the relay opens it)
        return True, f"/org/{org.id}/sessions?agent={agent.id}"
    if name == "pantheon_messages":
        opened = _open.get(agent.id)
        msgs = await take_messages(agent, opened.turn_id if opened else None)
        return True, _as_text(msgs) if msgs else "Nothing new from Pantheon."
    if name == "pantheon_report":
        summary = str(args.get("summary") or "").strip()
        if not summary:
            return False, "give a summary"
        await comms.send_direct(org.id, Sender("agent", agent.id), USER, summary,
                                meta={"report": True}, deliver=False)
        await _status(agent, agent.runtime_status or "working", summary.splitlines()[0][:200])
        return True, "Reported in Pantheon."
    if name == "pantheon_plan":
        steps = args.get("steps")
        if not isinstance(steps, list):
            return False, "give steps: a list of {text, status}"
        n = await set_plan(agent, steps)
        return True, f"Pantheon shows your plan ({n} steps)."
    if name == "pantheon_ask":
        return await ask(agent, org, str(args.get("question") or ""),
                         args.get("wait_minutes"))
    if name == "pantheon_status":
        return True, await overview()
    return False, f"no tool '{name}'"


async def set_plan(agent: Agent, steps: list[Any]) -> int:
    todos = []
    for s in steps[:50]:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text") or s.get("content") or s.get("step") or "").strip()
        status = str(s.get("status") or "pending")
        if text:
            todos.append({"text": text[:300], "status": status if status in
                          ("pending", "in_progress", "done") else
                          "done" if status == "completed" else "pending"})
    from app.services.orgs import agent_to_dict

    async with SessionLocal() as session:
        a = await session.get(Agent, agent.id)
        if a is None:
            return 0
        a.todos = todos
        await session.commit()
        await bus.publish("agent.updated", agent_to_dict(a), org_id=a.org_id, agent_id=a.id)
    return len(todos)


async def ask(agent: Agent, org: Org, question: str, wait: Any = None) -> tuple[bool, str]:
    question = question.strip()
    if not question:
        return False, "give the question"
    try:
        minutes = min(max(float(wait), 1.0), ASK_MAX_MIN) if wait is not None else 10.0
    except (TypeError, ValueError):
        minutes = 10.0
    await take_messages(agent)  # what came before the question isn't its answer
    await comms.send_direct(org.id, Sender("agent", agent.id), USER, question,
                            meta={"question": True})
    await _status(agent, "working", f"asked you in Pantheon: {question[:160]}")
    deadline = time.monotonic() + minutes * 60
    while time.monotonic() < deadline:
        msgs = await take_messages(agent)
        if msgs:
            await _status(agent, "working", "got your answer")
            return True, _as_text(msgs)
        await asyncio.sleep(ASK_POLL_S)
    return True, f"No answer in {minutes:g} minutes. Carry on with your best judgement, " \
                 "or ask again later."


async def overview() -> str:
    """Pantheon at a glance, for a linked session."""
    async with SessionLocal() as session:
        orgs = list((await session.execute(select(Org).where(Org.kind == "user")
                                           .order_by(Org.name))).scalars())
        agents = list((await session.execute(select(Agent).where(
            Agent.org_id.in_([o.id for o in orgs])))).scalars())
        open_tasks = dict((await session.execute(
            select(Task.org_id, func.count()).where(
                Task.status.not_in(("done", "cancelled"))).group_by(Task.org_id))).all())
        waiting = int(await session.scalar(select(func.count()).select_from(UserInboxItem)
                                           .where(UserInboxItem.read.is_(False))) or 0)
    lines = [f"Waiting for the user in Pantheon's Inbox: {waiting}."]
    for o in orgs:
        mine = [a for a in agents if a.org_id == o.id]
        busy = [a for a in mine if a.runtime_status not in ("idle", "") and a.status != "disabled"]
        lines.append(f"\n{o.name} ({o.status}): {len(mine)} agents, {len(busy)} at work, "
                     f"{open_tasks.get(o.id, 0)} open tasks.")
        for a in busy[:12]:
            lines.append(f"- {a.name}: {a.runtime_status}"
                         f"{': ' + a.runtime_detail[:160] if a.runtime_detail else ''}")
    return "\n".join(lines)


async def sessions() -> list[dict[str, Any]]:
    """The linked sessions, for the Settings panel: newest first, each with its folder's
    organization."""
    async with SessionLocal() as session:
        rows = list((await session.execute(select(Agent).where(Agent.kind == "linked")
                                           .order_by(Agent.updated_at.desc()))).scalars())
        names = dict((await session.execute(select(Org.id, Org.name).where(
            Org.id.in_({a.org_id for a in rows})))).all()) if rows else {}
    return [{"agentId": a.id, "orgId": a.org_id, "orgName": names.get(a.org_id, ""),
             "name": a.name,
             "tool": (a.runner or {}).get("tool"), "folder": (a.runner or {}).get("folder"),
             "status": a.runtime_status, "detail": a.runtime_detail,
             "working": a.id in _open,
             "updatedAt": a.updated_at.isoformat() if a.updated_at else None} for a in rows]
