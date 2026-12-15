"""Linked sessions: the user's own Claude Code, Codex or other tool, seen in Pantheon
through its MCP server, and steered from there."""

from __future__ import annotations

import json
import time
import tomllib
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app import mcplink
from app.core.db import SessionLocal
from app.models import Agent, Delivery, Message, Org, ToolCall, Turn, UserInboxItem
from app.services import comms, linked, linksetup
from app.services.comms import Sender

FOLDER = "C:\\Users\\me\\code\\shop"


@pytest.fixture
async def local(app_client):
    """A client that comes from this computer and names it as its host, as Claude Code's
    hooks do."""
    from app.main import app

    linked._open.clear()
    linked._hooked.clear()
    linked._feeds.clear()
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://127.0.0.1:8720") as c:
        yield c
    linked._open.clear()
    linked._hooked.clear()


def hook(event: str, **extra) -> dict:
    return {"hook_event_name": event, "session_id": "s-1", "cwd": FOLDER,
            "transcript_path": extra.pop("transcript_path", ""), **extra}


async def rows(model, *where):
    async with SessionLocal() as session:
        return list((await session.execute(select(model).where(*where))).scalars())


def transcript(path: Path, *texts: str) -> None:
    lines = []
    for i, t in enumerate(texts):
        msg = {"id": f"msg_{i}", "content": [{"type": "text", "text": t}],
               "usage": {"input_tokens": 10, "cache_read_input_tokens": 90,
                         "output_tokens": 5}}
        lines.append(json.dumps({"type": "assistant", "message": msg}))
        lines.append(json.dumps({"type": "assistant", "message": msg}))  # one per block
    with path.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


async def test_a_claude_code_session_shows_as_an_agent_with_its_turns_and_tools(local, tmp_path):
    log = tmp_path / "s-1.jsonl"
    log.write_text("", encoding="utf-8")
    t = {"transcript_path": str(log)}
    assert (await local.post("/api/v1/linked/hook/claude-code",
                             json=hook("SessionStart", source="startup", **t))).json() == {}
    (agent,) = await rows(Agent, Agent.kind == "linked")
    assert agent.name == "Claude Code"
    assert (await rows(Org, Org.id == agent.org_id))[0].name == "shop"
    assert agent.runner["folder"] == "c:/users/me/code/shop"

    await local.post("/api/v1/linked/hook/claude-code",
                     json=hook("UserPromptSubmit", prompt="Add a cart page", **t))
    await local.post("/api/v1/linked/hook/claude-code", json=hook(
        "PreToolUse", tool_name="Bash", tool_use_id="tu1", tool_input={"command": "ls"}, **t))
    await local.post("/api/v1/linked/hook/claude-code", json=hook(
        "PostToolUse", tool_name="Bash", tool_use_id="tu1", tool_input={"command": "ls"},
        tool_response={"stdout": "src\n", "stderr": ""}, **t))
    await local.post("/api/v1/linked/hook/claude-code", json=hook(
        "PostToolUse", tool_name="TodoWrite", tool_use_id="tu2", tool_input={"todos": [
            {"content": "Write the page", "status": "completed"},
            {"content": "Test it", "status": "in_progress"}]}, tool_response="ok", **t))
    await local.post("/api/v1/linked/hook/claude-code", json=hook(
        "PostToolUseFailure", tool_name="Edit", tool_use_id="tu3", tool_input={"file": "a"},
        error="no such file", **t))
    transcript(log, "Working on it", "The cart page is done.")
    await local.post("/api/v1/linked/hook/claude-code", json=hook("Stop", **t))

    (turn,) = await rows(Turn, Turn.agent_id == agent.id)
    assert turn.status == "completed" and turn.summary == "The cart page is done."
    assert (turn.input_tokens, turn.output_tokens) == (200, 10)  # each reply counted once
    calls = {c.name: c for c in await rows(ToolCall, ToolCall.turn_id == turn.id)}
    assert set(calls) == {"Bash", "TodoWrite", "Edit"}
    assert calls["Bash"].status == "ok" and "src" in calls["Bash"].result
    assert calls["Edit"].status == "error" and calls["Edit"].result == "no such file"
    (agent,) = await rows(Agent, Agent.id == agent.id)
    assert agent.todos == [{"text": "Write the page", "status": "done"},
                           {"text": "Test it", "status": "in_progress"}]
    assert agent.runtime_status == "idle"
    said = [(m.sender_type, m.content) for m in await rows(Message, Message.org_id == agent.org_id)
            if m.channel_id]
    assert ("user", "Add a cart page") in said and ("agent", "The cart page is done.") in said
    # Recorded, not sent: nothing lands in the user's Inbox for the session's own chat.
    assert await rows(UserInboxItem) == []


async def test_what_the_user_writes_in_pantheon_steers_the_session(local):
    await local.post("/api/v1/linked/hook/claude-code", json=hook("UserPromptSubmit",
                                                                  prompt="Refactor"))
    (agent,) = await rows(Agent, Agent.kind == "linked")
    await comms.send_direct(agent.org_id, Sender.user(), agent.id, "Use the new API please")
    # The runtime never takes a turn for it: the message waits for the session.
    (d,) = await rows(Delivery, Delivery.agent_id == agent.id)
    assert d.status == "pending"

    out = (await local.post("/api/v1/linked/hook/claude-code", json=hook(
        "PostToolUse", tool_name="Read", tool_use_id="r1", tool_input={},
        tool_response="x"))).json()
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "Use the new API please" in context and context.startswith(linked.STEER_NOTE)
    (d,) = await rows(Delivery, Delivery.agent_id == agent.id)
    assert d.status == "done" and d.turn_id  # handed over once

    # A message that comes as it finishes keeps it going instead.
    await comms.send_direct(agent.org_id, Sender.user(), agent.id, "And add tests")
    stop = (await local.post("/api/v1/linked/hook/claude-code", json=hook("Stop"))).json()
    assert stop["decision"] == "block" and "And add tests" in stop["reason"]
    assert (await rows(Turn, Turn.agent_id == agent.id))[0].status == "running"
    stop = (await local.post("/api/v1/linked/hook/claude-code",
                             json=hook("Stop", last_assistant_message="Done, with tests."))).json()
    assert stop == {}
    assert (await rows(Turn, Turn.agent_id == agent.id))[0].summary == "Done, with tests."


async def test_mcp_tools_report_plan_read_and_ask(local):
    async def call(name, **args):
        r = await local.post("/api/v1/linked/call", json={
            "tool": "codex", "folder": "/home/me/api", "name": name, "arguments": args})
        return r.json()

    names = [t["name"] for t in (await local.get("/api/v1/linked/tools")).json()]
    assert names == ["pantheon_open", "pantheon_messages", "pantheon_report", "pantheon_plan",
                     "pantheon_ask", "pantheon_status"]
    assert (await call("pantheon_report", summary="Tests pass; doing the docs next."))["ok"]
    (agent,) = await rows(Agent, Agent.kind == "linked")
    assert (await call("pantheon_open"))["text"] == \
        f"/org/{agent.org_id}/sessions?agent={agent.id}"
    assert agent.name == "Codex" and agent.runtime_detail.startswith("Tests pass")
    assert (await call("pantheon_plan", steps=[{"text": "Docs", "status": "in_progress"}]))["ok"]
    assert (await rows(Agent, Agent.id == agent.id))[0].todos == [
        {"text": "Docs", "status": "in_progress"}]
    assert (await call("pantheon_messages"))["text"] == "Nothing new from Pantheon."
    await comms.send_direct(agent.org_id, Sender.user(), agent.id, "Ship it after docs")
    assert "Ship it after docs" in (await call("pantheon_messages"))["text"]
    status = (await call("pantheon_status"))["text"]
    assert "api (" in status and "Waiting for the user" in status
    assert not (await call("nope"))["ok"]


async def test_one_organization_per_folder_with_an_agent_per_tool(local):
    async def start(tool, folder):
        await local.post("/api/v1/linked/events", json={
            "tool": tool, "folder": folder, "session": "", "events": []})

    await start("claude-code", "C:\\work\\shop")
    await start("codex", "c:/work/shop/")  # the same folder, spelled differently
    await start("claude-code", "C:\\work\\shop")  # a second session: the same agent
    await start("claude-code", "/home/me/blog")
    await start("codex", "/srv/other/shop")  # another "shop": named after its parent too
    agents = await rows(Agent, Agent.kind == "linked")
    orgs = {o.id: o for o in await rows(Org)}
    by_org: dict[str, set[str]] = {}
    for a in agents:
        by_org.setdefault(orgs[a.org_id].name, set()).add(a.name)
    assert by_org == {"shop": {"Claude Code", "Codex"}, "blog": {"Claude Code"},
                      "shop (other)": {"Codex"}}
    listed = (await local.get("/api/v1/linked")).json()["sessions"]
    assert {(s["orgName"], s["name"]) for s in listed} == {
        ("shop", "Claude Code"), ("shop", "Codex"), ("blog", "Claude Code"),
        ("shop (other)", "Codex")}


async def test_ask_waits_for_the_users_answer_in_pantheon(local, monkeypatch):
    import asyncio

    monkeypatch.setattr(linked, "ASK_POLL_S", 0.05)
    agent, org = await linked.agent_for("claude-code", FOLDER)

    async def answer():
        while not await rows(UserInboxItem, UserInboxItem.kind == "message"):
            await asyncio.sleep(0.02)
        await comms.send_direct(org.id, Sender.user(), agent.id, "Use Postgres")

    task = asyncio.create_task(answer())
    ok, text = await linked.ask(agent, org, "Which database?", 1)
    await task
    assert ok and "Use Postgres" in text
    (item,) = await rows(UserInboxItem, UserInboxItem.kind == "message")
    assert item.title == "Which database?"


CLAUDE_LINES = [
    {"type": "user", "message": {"role": "user", "content": "Add a cart page"}},
    {"type": "user", "isMeta": True, "message": {"content": "<system-reminder>x"}},
    {"type": "assistant", "message": {"id": "m1", "stop_reason": "tool_use", "content": [
        {"type": "text", "text": "Looking first."}], "usage": {"input_tokens": 10,
                                                              "output_tokens": 5}}},
    {"type": "assistant", "message": {"id": "m1", "stop_reason": "tool_use", "content": [
        {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}],
        "usage": {"input_tokens": 10, "output_tokens": 5}}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1",
                                              "content": "src\n", "is_error": False}]}},
    {"type": "assistant", "message": {"id": "m2", "stop_reason": "tool_use", "content": [
        {"type": "tool_use", "id": "tu2", "name": "TodoWrite", "input": {"todos": [
            {"content": "Write the page", "status": "in_progress"}]}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu2",
                                              "content": "ok"}]}},
    {"type": "assistant", "isSidechain": True, "message": {"id": "x", "content": [
        {"type": "text", "text": "a subagent's own"}]}},
    {"type": "assistant", "message": {"id": "m3", "stop_reason": "end_turn", "content": [
        {"type": "text", "text": "The cart page is done."}],
        "usage": {"input_tokens": 100, "cache_read_input_tokens": 80, "output_tokens": 20}}},
]


def test_reading_a_claude_code_transcript():
    r = mcplink.ClaudeReader()
    evs = [e for line in CLAUDE_LINES for e in r.events(line)]
    assert [e["kind"] for e in evs] == ["prompt", "usage", "note", "usage", "tool", "result",
                                        "tool", "result", "usage", "reply"]
    assert evs[-1]["text"] == "The cart page is done." and evs[-2]["in"] == 180
    assert r.events({"type": "user", "message": {"content": "[Request interrupted by user]"}}) \
        == [{"kind": "stopped"}]
    assert r.events({"type": "user", "message": {"content": "<command-name>/clear"}}) == []


def test_reading_a_codex_transcript_old_and_new():
    r = mcplink.CodexReader()
    old = [  # codex 0.2x
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "<environment_context>\nCurrent working directory: x"}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix it"}]},
        {"type": "function_call", "name": "shell", "call_id": "c1",
         "arguments": json.dumps({"command": ["ls"]})},
        {"type": "function_call_output", "call_id": "c1",
         "output": json.dumps({"output": "boom", "metadata": {"exit_code": 1}})},
        {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "Fixed."}]},
    ]
    evs = [e for line in old for e in r.events(line)]
    assert [e["kind"] for e in evs] == ["prompt", "tool", "result", "note"]
    assert evs[1]["input"] == {"command": ["ls"]} and evs[2] == {
        "kind": "result", "id": "c1", "ok": False, "output": "boom"}
    new = [
        {"type": "response_item", "payload": {"type": "function_call", "name": "update_plan",
                                              "call_id": "c2", "arguments": json.dumps(
                                                  {"plan": [{"step": "Tests",
                                                             "status": "completed"}]})}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 50, "output_tokens": 7}}}},
        {"type": "event_msg", "payload": {"type": "task_complete",
                                          "last_agent_message": "All done."}},
    ]
    evs = [e for line in new for e in r.events(line)]
    assert [e["kind"] for e in evs] == ["tool", "usage", "reply"]
    assert evs[1]["in"] == 50 and evs[2]["text"] == "All done."


def test_finding_and_following_a_session(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc")
    started = time.time()
    f = mcplink.Follower(mcplink.ClaudeReader(), FOLDER, started)
    assert f.poll() == []  # not written yet
    d = tmp_path / "claude" / "projects" / "C--Users-me-code-shop"
    d.mkdir(parents=True)
    (d / "other.jsonl").write_text(json.dumps(CLAUDE_LINES[0]) + "\n", encoding="utf-8")
    assert f.poll() == []  # another session in the same folder isn't this one
    log = d / "abc.jsonl"
    with log.open("w", encoding="utf-8") as out:
        out.write(json.dumps(CLAUDE_LINES[0]) + "\n" + json.dumps(CLAUDE_LINES[3])[:40])
    assert [e["kind"] for e in f.poll()] == ["prompt"]  # a half-written line waits
    with log.open("a", encoding="utf-8") as out:
        out.write(json.dumps(CLAUDE_LINES[3])[40:] + "\n")
    assert [e["kind"] for e in f.poll()] == ["usage", "tool"]
    assert f.session == "abc"

    # Codex: its session is the newest one started in this folder.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    day = tmp_path / "codex" / "sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    meta = {"type": "session_meta", "payload": {"id": "r1", "cwd": FOLDER.lower() + "\\"}}
    (day / "rollout-x.jsonl").write_text(json.dumps(meta) + "\n" + json.dumps(
        {"type": "message", "role": "user", "content": [{"type": "input_text",
                                                          "text": "Go"}]}) + "\n",
                                          encoding="utf-8")
    elsewhere = {"type": "session_meta", "payload": {"id": "r2", "cwd": "/somewhere/else"}}
    (day / "rollout-y.jsonl").write_text(json.dumps(elsewhere) + "\n", encoding="utf-8")
    c = mcplink.Follower(mcplink.CodexReader(), FOLDER, started)
    assert [e["kind"] for e in c.poll()] == ["prompt"] and c.session == "rollout-x"
    # Older Codex doesn't say when a turn ends: quiet with no call in flight is the end.
    monkeypatch.setattr(mcplink, "QUIET_END_S", 0.0)
    time.sleep(0.01)
    assert c.poll() == [{"kind": "end"}] and c.poll() == []


async def test_a_session_is_followed_from_its_transcript(local):
    r = mcplink.ClaudeReader()
    evs = [e for line in CLAUDE_LINES for e in r.events(line)]

    async def post(events, session="s-9"):
        return await local.post("/api/v1/linked/events", json={
            "tool": "claude-code", "folder": FOLDER, "session": session, "events": events})

    assert (await post([])).json() == {"ok": True}  # the session starts: it's there
    (agent,) = await rows(Agent, Agent.kind == "linked")
    assert agent.name == "Claude Code" and agent.runtime_detail == \
        "Claude Code session open"
    await post(evs[:6])
    assert agent.id in linked._open
    await post(evs[6:])
    (turn,) = await rows(Turn, Turn.agent_id == agent.id)
    assert turn.status == "completed" and turn.summary == "The cart page is done."
    assert (turn.input_tokens, turn.output_tokens) == (190, 25)  # m1 once, then m3
    calls = {c.name: c for c in await rows(ToolCall, ToolCall.turn_id == turn.id)}
    assert calls["Bash"].status == "ok" and calls["Bash"].result == "src\n"
    (agent,) = await rows(Agent, Agent.id == agent.id)
    assert agent.todos == [{"text": "Write the page", "status": "in_progress"}]
    said = [(m.sender_type, m.content) for m in await rows(Message, Message.org_id == agent.org_id)
            if m.channel_id]
    assert said == [("user", "Add a cart page"), ("agent", "The cart page is done.")]

    # Interrupted, then a turn that ends without a reply of its own, then the session ends.
    await post([{"kind": "prompt", "text": "Now the checkout"}, {"kind": "stopped"}])
    await post([{"kind": "prompt", "text": "Go on"}, {"kind": "note", "text": "Halfway."},
                {"kind": "end"}])
    await post([{"kind": "prompt", "text": "One more"}, {"kind": "closed"}])
    turns = await rows(Turn, Turn.agent_id == agent.id)
    assert sorted((t.status, t.summary) for t in turns) == sorted([
        ("completed", "The cart page is done."), ("stopped", ""), ("completed", "Halfway."),
        ("stopped", "")])
    assert (await rows(Agent, Agent.id == agent.id))[0].runtime_detail == "session ended"

    # A session whose hooks report it isn't followed twice.
    await local.post("/api/v1/linked/hook/claude-code",
                     json=hook("SessionStart") | {"session_id": "s-10"})
    await post([{"kind": "prompt", "text": "twice?"}], session="s-10")
    assert len(await rows(Turn, Turn.agent_id == agent.id)) == 4


async def test_a_session_ended_without_a_word_is_caught_up_from_its_transcript(local, tmp_path):
    """Its tool killed Pantheon's MCP server before it sent the reply: once the server has
    been quiet a while, Pantheon reads the rest of the transcript itself."""
    log = tmp_path / "s-11.jsonl"
    lines = [json.dumps(x) for x in CLAUDE_LINES]
    log.write_text("\n".join(lines[:5]) + "\n", encoding="utf-8")
    r = mcplink.ClaudeReader()
    sent = [e for line in CLAUDE_LINES[:5] for e in r.events(line)]
    await local.post("/api/v1/linked/events", json={
        "tool": "claude-code", "folder": FOLDER, "session": "s-11", "events": sent,
        "transcript": str(log), "offset": log.stat().st_size})
    with log.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines[5:]) + "\n")  # what it wrote after the server was gone
    (agent,) = await rows(Agent, Agent.kind == "linked")
    await linked.sweep()  # not quiet long enough yet
    assert agent.id in linked._open
    await linked.sweep(now=time.monotonic() + linked.GONE_S + 1)
    (turn,) = await rows(Turn, Turn.agent_id == agent.id)
    assert turn.status == "completed" and turn.summary == "The cart page is done."
    assert {c.name for c in await rows(ToolCall, ToolCall.turn_id == turn.id)} == {
        "Bash", "TodoWrite"}
    assert (await rows(Agent, Agent.id == agent.id))[0].runtime_detail == "session ended"
    assert agent.id not in linked._feeds


async def test_turns_left_open_by_the_last_engine_run_are_closed_at_start(local):
    await local.post("/api/v1/linked/events", json={
        "tool": "codex", "folder": "/srv/app", "session": "r",
        "events": [{"kind": "prompt", "text": "Go"}]})
    linked._open.clear()  # the engine restarted
    await linked.start()
    await linked.stop()
    (turn,) = await rows(Turn)
    assert turn.status == "stopped"


async def test_the_mcp_server_over_http(local):
    head = {"accept": "application/json, text/event-stream"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"}}}
    r = await local.post("/mcp?tool=claude-code&folder=/w/site", json=init, headers=head)
    assert r.status_code == 200, r.text
    r = await local.post("/mcp?tool=claude-code&folder=/w/site", headers=head, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "pantheon_report", "arguments": {"summary": "Halfway"}}})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["content"][0]["text"] == "Reported in Pantheon."
    (agent,) = await rows(Agent, Agent.kind == "linked")
    assert agent.name == "Claude Code"
    assert (await rows(Org, Org.id == agent.org_id))[0].name == "site"


async def test_a_page_cannot_reach_it_through_another_host_name(app_client):
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://evil.example") as c:
        r = await c.post("/api/v1/linked/hook/claude-code", json=hook("SessionStart"))
    assert r.status_code == 403
    assert await rows(Agent, Agent.kind == "linked") == []


async def test_linked_agents_are_never_offered_as_a_kind(app_client):
    kinds = [k["id"] for k in (await app_client.get("/api/v1/agent-kinds")).json()]
    assert "linked" not in kinds and "human" in kinds


async def test_connect_claude_keeps_the_users_hooks(local, tmp_path, monkeypatch):
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    theirs = {"type": "command", "command": "my-hook"}
    path.write_text(json.dumps({"model": "opus", "hooks": {"Stop": [{"hooks": [theirs]}]}}),
                    encoding="utf-8")
    monkeypatch.setattr(linksetup, "claude_settings_path", lambda: path)
    user = tmp_path / ".claude.json"
    monkeypatch.setattr(linksetup, "claude_user_path", lambda: user)
    ran = []

    async def fake_claude(*args):
        ran.append(args)
        if args[:2] == ("mcp", "add"):
            user.write_text(json.dumps({"mcpServers": {"pantheon": {}}}), encoding="utf-8")
        return 0, ""

    monkeypatch.setattr(linksetup, "_claude", fake_claude)
    # Adding Pantheon is the MCP server alone: their settings aren't touched.
    before = path.read_text(encoding="utf-8")
    assert (await local.post("/api/v1/linked/connect/claude-code")).json()["ok"]
    assert path.read_text(encoding="utf-8") == before
    assert linksetup.claude_connected() and not linksetup.claude_steer()
    add = next(a for a in ran if a[:2] == ("mcp", "add"))
    assert "mcplink.py" in " ".join(add) and "--tool" not in add
    # Steering adds the hooks, once however often, next to theirs.
    for _ in range(2):
        assert (await local.post("/api/v1/linked/connect/claude-code?steer=true")).json()["ok"]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "opus"
    assert data["hooks"]["Stop"][0]["hooks"] == [theirs]
    assert len(data["hooks"]["Stop"]) == 2 and len(data["hooks"]["PreToolUse"]) == 1
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["url"].endswith(
        "/api/v1/linked/hook/claude-code")
    assert linksetup.claude_steer()
    await local.post("/api/v1/linked/disconnect/claude-code")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"] == {"Stop": [{"hooks": [theirs]}]}
    assert not linksetup.claude_steer()
    assert ran[-1][:2] == ("mcp", "remove")


async def test_connect_codex_writes_valid_toml(local, tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('model = "o3"\n\n[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
    monkeypatch.setattr(linksetup, "codex_config_path", lambda: path)
    for _ in range(2):
        assert (await local.post("/api/v1/linked/connect/codex")).json()["ok"]
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["model"] == "o3" and data["mcp_servers"]["other"]["command"] == "x"
    args = data["mcp_servers"]["pantheon"]["args"]
    assert args[0] == "-I" and args[1].endswith("mcplink.py") and "--tool" not in args
    assert args[2:4] == ["--url", linksetup.base_url()] and "notify" not in data
    await local.post("/api/v1/linked/disconnect/codex")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "pantheon" not in data["mcp_servers"] and data["model"] == "o3"


async def test_the_relay_is_a_working_mcp_server(local):
    """app/mcplink.py over real stdio, as Claude Code starts it, relaying to the engine."""
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    script = Path(linksetup.__file__).resolve().parents[1] / "mcplink.py"
    params = StdioServerParameters(command=sys.executable, args=[
        "-I", str(script), "--url", "http://127.0.0.1:9"])  # nothing listens there
    async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
        await s.initialize()
        tools = await s.list_tools()
        opened = await s.call_tool("pantheon_open", {})
    # Pantheon isn't running: opening it is still offered, and says so plainly.
    assert [t.name for t in tools.tools] == ["pantheon_open"]
    assert opened.is_error and "isn't running" in opened.content[0].text


def test_the_client_says_which_tool_it_is():
    assert mcplink.tool_id("claude-code") == "claude-code"
    assert mcplink.tool_id("codex-mcp-client") == "codex"
    assert mcplink.tool_id("Cursor (vscode)") == "cursor-vscode"
    assert mcplink.tool_id("") == "mcp"
