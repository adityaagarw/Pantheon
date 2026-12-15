"""Pantheon as an MCP server for the user's own tools: Claude Code, Codex, Cursor, Gemini
CLI, or any MCP client. Adding it to a tool is the whole setup:

    python -I <engine>/app/mcplink.py [--url http://127.0.0.1:8720] [--app <Pantheon.exe>]

The tool starts it with each session, in the session's folder. From then on:
- The session shows in Pantheon (an agent in "Your tools", one per tool and folder).
- Its work shows there live. For Claude Code and Codex this follows the session's own
  transcript (prompts, tool calls and results, plan, replies, tokens); any other tool
  shows what the session reports through the tools below.
- The session gets Pantheon's tools: open Pantheon on this session (``pantheon_open``,
  which starts the app if it isn't running), report progress, show its plan, read what
  the user wrote to it from Pantheon, ask the user there, and see Pantheon's own work.

Which tool started it comes from the MCP handshake (``--tool`` overrides it). It imports
only the MCP SDK, httpx and anyio, so it runs as a plain script; ``-I`` keeps the session's
folder off the import path. Another computer reaches Pantheon in server mode with ``--url``
and the access code in PANTHEON_ACCESS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

TIMEOUT = httpx.Timeout(30.0, connect=5.0)
ASK_TIMEOUT = httpx.Timeout(3700.0, connect=5.0)  # pantheon_ask waits up to an hour
POLL_S = 1.0
HEARTBEAT_S = 10.0  # Pantheon hears from us at least this often (it waits 30 s)
# A turn with no tool call in flight and nothing new for this long has ended (for tools
# whose transcript doesn't say so).
QUIET_END_S = 4.0
FIND_FOR_S = 600.0  # how long to look for a session's transcript after it starts
MAX_READ = 4 * 1024 * 1024  # of a transcript, per poll
MAX_TEXT = 20_000
BACKLOG = 2000  # events kept while Pantheon is away
APP_WAIT_S = 45.0
INSTRUCTIONS = (
    "Pantheon is the app where the user watches this session's work alongside their other "
    "agents. When they ask to open, show or see Pantheon, call pantheon_open. For long work, "
    "show your plan with pantheon_plan and report milestones with pantheon_report; between "
    "steps, pantheon_messages has anything they wrote to you from Pantheon.")
OPEN_TOOL = {
    "name": "pantheon_open",
    "description": "Open Pantheon on this session, starting the app if it isn't running. "
                   "Use when the user asks to open, show or see Pantheon.",
    "parameters": {"type": "object", "properties": {}}}


def _args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--tool", default="", help="which tool this is (default: from the client)")
    p.add_argument("--url", default=os.environ.get("PANTHEON_URL", "http://127.0.0.1:8720"))
    p.add_argument("--app", default="", help="the Pantheon app, started by pantheon_open")
    return p.parse_args(argv)


def _headers() -> dict[str, str]:
    code = os.environ.get("PANTHEON_ACCESS", "")
    return {"Authorization": f"Bearer {code}"} if code else {}


def tool_id(client_name: str) -> str:
    """A short id for the client that started us: claude-code, codex, or its own name."""
    n = (client_name or "").lower()
    if "claude" in n and "code" in n:
        return "claude-code"
    if "codex" in n:
        return "codex"
    return re.sub(r"[^a-z0-9]+", "-", n).strip("-")[:32] or "mcp"


def _clip(value: Any, limit: int = MAX_TEXT) -> str:
    """A tool's output as text: an MCP result's text blocks, a shell's stdout and stderr,
    or JSON."""
    if value is None:
        return ""
    if not isinstance(value, str):
        blocks = value.get("content") if isinstance(value, dict) else value
        if isinstance(blocks, list):
            parts = [b.get("text", "") for b in blocks
                     if isinstance(b, dict) and b.get("type") == "text"]
            if any(parts):
                value = "\n".join(parts)
        if isinstance(value, dict) and "stdout" in value:
            value = "\n".join(str(value.get(k) or "") for k in ("stdout", "stderr")).strip()
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(value) <= limit else value[:limit] + "\n… (cut)"


def _same_folder(a: str, b: str) -> bool:
    def key(f: str) -> str:
        f = f.strip().replace("\\", "/").rstrip("/")
        return f.lower() if re.match(r"^[A-Za-z]:", f) else f
    return bool(a) and key(a) == key(b)


# --- reading a session's transcript ------------------------------------------------------
#
# Each reader turns transcript entries into events Pantheon understands:
#   prompt {text} · tool {id, name, input} · result {id, ok, output} · note {text}
#   usage {id, in, out} · reply {text} (the turn is done) · stopped (the user interrupted)


class ClaudeReader:
    """Claude Code: ~/.claude/projects/<folder>/<session id>.jsonl"""

    tool = "claude-code"

    @staticmethod
    def find(folder: str, since: float) -> Path | None:
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        if sid:  # this session's own, never another one in the same folder
            found = list(root.glob(f"*/{sid}.jsonl")) if root.is_dir() else []
            return found[0] if found else None
        d = root / re.sub(r"[^A-Za-z0-9]", "-", folder)
        found = [p for p in d.glob("*.jsonl") if p.stat().st_mtime >= since] if d.is_dir() else []
        return max(found, key=lambda p: p.stat().st_mtime) if found else None

    def events(self, e: dict[str, Any]) -> list[dict[str, Any]]:
        if e.get("isSidechain") or e.get("isMeta"):
            return []
        msg = e.get("message")
        if not isinstance(msg, dict):
            return []
        content = msg.get("content")
        if e.get("type") == "user":
            if isinstance(content, str):
                return self._prompt(content)
            out: list[dict[str, Any]] = []
            texts = []
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    out.append({"kind": "result", "id": str(b.get("tool_use_id") or ""),
                                "ok": not b.get("is_error"), "output": _clip(b.get("content"))})
                elif b.get("type") == "text":
                    texts.append(str(b.get("text") or ""))
            return out + (self._prompt("\n".join(texts)) if texts else [])
        if e.get("type") != "assistant":
            return []
        out = []
        u = msg.get("usage")
        if isinstance(u, dict) and msg.get("id"):
            out.append({"kind": "usage", "id": str(msg["id"]),
                        "in": int(u.get("input_tokens") or 0)
                        + int(u.get("cache_read_input_tokens") or 0)
                        + int(u.get("cache_creation_input_tokens") or 0),
                        "out": int(u.get("output_tokens") or 0)})
        text = ""
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                out.append({"kind": "tool", "id": str(b.get("id") or ""),
                            "name": str(b.get("name") or "tool"), "input": b.get("input")})
            elif b.get("type") == "text":
                text += str(b.get("text") or "")
        if text.strip():
            done = msg.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens")
            out.append({"kind": "reply" if done else "note", "text": text.strip()})
        return out

    @staticmethod
    def _prompt(text: str) -> list[dict[str, Any]]:
        text = text.strip()
        if not text:
            return []
        if text.startswith("[Request interrupted"):
            return [{"kind": "stopped"}]
        if re.match(r"^<(command-|local-command|system-reminder|bash-|task-notification)", text):
            return []  # the tool's own bookkeeping, not something the user typed
        return [{"kind": "prompt", "text": text}]


class CodexReader:
    """Codex: ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl, older and newer formats."""

    tool = "codex"

    @staticmethod
    def find(folder: str, since: float) -> Path | None:
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        found = []
        for day in (datetime.now(), datetime.now() - timedelta(days=1)):
            d = root / day.strftime("%Y/%m/%d")
            for p in d.glob("rollout-*.jsonl") if d.is_dir() else []:
                if p.stat().st_mtime >= since and _same_folder(CodexReader._cwd(p), folder):
                    found.append(p)
        return max(found, key=lambda p: p.stat().st_mtime) if found else None

    @staticmethod
    def _cwd(path: Path) -> str:
        try:
            with path.open(encoding="utf-8", errors="replace") as f:
                head = [f.readline() for _ in range(30)]
        except OSError:
            return ""
        for line in head:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            p = e.get("payload") if isinstance(e.get("payload"), dict) else e
            if isinstance(p, dict) and isinstance(p.get("cwd"), str):
                return p["cwd"]
            for b in p.get("content") or [] if isinstance(p, dict) else []:
                m = re.search(r"Current working directory: (.+)", str(
                    b.get("text") or "") if isinstance(b, dict) else "")
                if m:
                    return m.group(1).strip()
        return ""

    def __init__(self) -> None:
        self.n = 0

    def events(self, e: dict[str, Any]) -> list[dict[str, Any]]:
        kind = e.get("type")
        if kind == "event_msg" and isinstance(e.get("payload"), dict):
            p = e["payload"]
            if p.get("type") == "token_count":
                last = (p.get("info") or {}).get("last_token_usage") or {}
                self.n += 1
                return [{"kind": "usage", "id": f"t{self.n}",
                         "in": int(last.get("input_tokens") or 0),
                         "out": int(last.get("output_tokens") or 0)}] if last else []
            if p.get("type") == "task_complete":
                return [{"kind": "reply", "text": str(p.get("last_agent_message") or "")}]
            if p.get("type") == "turn_aborted":
                return [{"kind": "stopped"}]
            return []
        if kind == "response_item" and isinstance(e.get("payload"), dict):
            e = e["payload"]
            kind = e.get("type")
        if kind == "message":
            text = "".join(str(b.get("text") or "") for b in e.get("content") or []
                           if isinstance(b, dict)).strip()
            if not text or re.match(r"^<(environment_context|user_instructions)", text):
                return []
            if e.get("role") == "user":
                return [{"kind": "prompt", "text": text}]
            return [{"kind": "note", "text": text}] if e.get("role") == "assistant" else []
        if kind in ("function_call", "custom_tool_call", "local_shell_call"):
            raw = e.get("arguments") if kind == "function_call" else (
                e.get("input") if kind == "custom_tool_call" else e.get("action"))
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                args = {"input": raw}
            name = str(e.get("name") or ("shell" if kind == "local_shell_call" else "tool"))
            return [{"kind": "tool", "id": str(e.get("call_id") or e.get("id") or ""),
                     "name": name, "input": args}]
        if kind in ("function_call_output", "custom_tool_call_output"):
            out = e.get("output")
            ok = True
            try:
                parsed = json.loads(out) if isinstance(out, str) else out
                if isinstance(parsed, dict) and "output" in parsed:
                    code = (parsed.get("metadata") or {}).get("exit_code")
                    ok, out = code in (None, 0), parsed["output"]
            except ValueError:
                pass
            return [{"kind": "result", "id": str(e.get("call_id") or ""), "ok": ok,
                     "output": _clip(out)}]
        return []


READERS: dict[str, type[ClaudeReader] | type[CodexReader]] = {
    "claude-code": ClaudeReader, "codex": CodexReader}


class Follower:
    """Follows one session's transcript and turns new lines into events."""

    def __init__(self, reader: ClaudeReader | CodexReader, folder: str, since: float) -> None:
        self.reader, self.folder, self.since = reader, folder, since
        self.path: Path | None = None
        self.offset = 0
        self.rest = b""
        self.open_calls: set[str] = set()
        self.in_turn = False
        self.last_new = time.monotonic()

    @property
    def session(self) -> str:
        return self.path.stem if self.path else ""

    @property
    def done_to(self) -> int | None:
        """How far into the transcript the events so far go (whole lines only)."""
        return self.offset - len(self.rest) if self.path else None

    def poll(self) -> list[dict[str, Any]]:
        if self.path is None:
            if time.time() - self.since > FIND_FOR_S:
                return []
            self.path = self.reader.find(self.folder, self.since - 5)
            if self.path is None:
                return []
            # A session resumed from earlier: what came before we started isn't news.
            st = self.path.stat()
            made = getattr(st, "st_birthtime", st.st_ctime)
            self.offset = st.st_size if made < self.since - 5 else 0
        try:
            with self.path.open("rb") as f:
                f.seek(self.offset)
                data = f.read(MAX_READ)
        except OSError:
            return []
        self.offset += len(data)
        lines = (self.rest + data).split(b"\n")
        self.rest = lines.pop()
        out: list[dict[str, Any]] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.extend(self.reader.events(entry))
        return self._track(out)

    def _track(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.monotonic()
        if events:
            self.last_new = now
        for ev in events:
            k = ev["kind"]
            if k == "prompt":
                self.in_turn, self.open_calls = True, set()
            elif k == "tool":
                self.in_turn = True
                self.open_calls.add(ev["id"])
            elif k == "result":
                self.open_calls.discard(ev["id"])
            elif k in ("reply", "stopped"):
                self.in_turn, self.open_calls = False, set()
        if self.in_turn and not self.open_calls and now - self.last_new > QUIET_END_S \
                and isinstance(self.reader, CodexReader):
            self.in_turn = False  # older Codex doesn't write when a turn is done
            events.append({"kind": "end"})
        return events


# --- the server -----------------------------------------------------------------------------


class Link:
    def __init__(self, url: str, tool: str, app: str) -> None:
        self.url, self.tool_override, self.app = url, tool, app
        self.folder = os.getcwd()
        self.started = time.time()
        self.tool = tool or ""
        self.follower: Follower | None = None
        self.backlog: deque[dict[str, Any]] = deque(maxlen=BACKLOG)
        self.known = anyio.Event()  # set once we know which tool started us

    def identify(self, ctx: Any) -> None:
        if self.known.is_set():
            return
        name = ""
        try:
            name = ctx.session.client_params.client_info.name
        except AttributeError:
            pass
        if not name and os.environ.get("CLAUDE_CODE_SESSION_ID"):
            name = "claude-code"
        self.tool = self.tool_override or tool_id(name)
        reader = READERS.get(self.tool)
        if reader is not None:
            self.follower = Follower(reader(), self.folder, self.started)
        self.known.set()

    async def _post(self, path: str, body: dict[str, Any], timeout: Any = TIMEOUT) -> Any:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(f"{self.url}{path}", headers=_headers(), json=body)
        r.raise_for_status()
        return r.json()

    async def send(self, events: list[dict[str, Any]]) -> bool:
        """Send what happened (or just say we're here); kept for later if Pantheon is away."""
        self.backlog.extend(events)
        f = self.follower
        try:
            while True:
                batch = [self.backlog[i] for i in range(min(200, len(self.backlog)))]
                await self._post("/api/v1/linked/events", {
                    "tool": self.tool, "folder": self.folder,
                    "session": f.session if f else "",
                    "transcript": str(f.path) if f and f.path else "",
                    "offset": f.done_to if f and len(batch) == len(self.backlog) else None,
                    "events": batch})
                for _ in batch:
                    self.backlog.popleft()
                if not self.backlog:
                    return True
        except (httpx.HTTPError, ValueError):
            return False

    async def watch(self) -> None:
        with anyio.move_on_after(15):  # a client that never lists tools: go by the env
            await self.known.wait()
        self.identify(None)
        here, last = False, 0.0
        while True:
            events = self.follower.poll() if self.follower else []
            if events or self.backlog or not here or time.monotonic() - last > HEARTBEAT_S:
                if await self.send(events):
                    here, last = True, time.monotonic()
            await anyio.sleep(POLL_S)

    async def closed(self) -> None:
        events = self.follower.poll() if self.follower else []
        with anyio.move_on_after(3):
            await self.send([*events, {"kind": "closed"}])

    async def list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        self.identify(ctx)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                r = await client.get(f"{self.url}/api/v1/linked/tools", headers=_headers())
            found = r.json() if r.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            found = []
        if not any(t.get("name") == OPEN_TOOL["name"] for t in found):
            found = [OPEN_TOOL, *found]  # opening Pantheon works even when it isn't running
        return types.ListToolsResult(tools=[
            types.Tool(name=t["name"], description=t["description"],
                       input_schema=t.get("parameters") or {"type": "object", "properties": {}})
            for t in found])

    async def call_tool(self, ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        self.identify(ctx)
        if params.name == "pantheon_open":
            ok, text = await self.open()
        else:
            ok, text = await self.call(params.name, params.arguments or {})
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                    is_error=not ok)

    async def call(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        timeout = ASK_TIMEOUT if name == "pantheon_ask" else TIMEOUT
        try:
            body = await self._post("/api/v1/linked/call", {
                "tool": self.tool, "folder": self.folder, "name": name, "arguments": args,
                "session": self.follower.session if self.follower else ""}, timeout)
        except (httpx.HTTPError, ValueError) as e:
            return False, f"Pantheon isn't reachable at {self.url} ({e}). Is it open?"
        return bool(body.get("ok")), str(body.get("text") or "")

    async def open(self) -> tuple[bool, str]:
        """Open Pantheon on this session: start the app first if it isn't running."""
        started = False
        ok, path = await self.call("pantheon_open", {})
        if not ok and self.app and Path(self.app).exists():
            subprocess.Popen([self.app], cwd=str(Path(self.app).parent),  # noqa: S603
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            started = True
            with anyio.move_on_after(APP_WAIT_S):
                while not ok:
                    await anyio.sleep(1.5)
                    await self.send([])
                    ok, path = await self.call("pantheon_open", {})
        if not ok:
            return False, ("Pantheon isn't running" + (" and didn't start in time." if started
                           else f" (nothing answers at {self.url}). Start the Pantheon app."))
        link = self.url + path
        opened = webbrowser.open(link)
        return True, (("Started Pantheon and opened" if started else "Opened")
                      + f" this session there: {link}" if opened else
                      f"This session in Pantheon: {link} (open it in a browser)")

    def server(self) -> Server:
        return Server("pantheon", version="2.1.0", instructions=INSTRUCTIONS,
                      on_list_tools=self.list_tools, on_call_tool=self.call_tool)


def main(argv: list[str] | None = None) -> None:
    opts = _args(argv)
    link = Link(opts.url.rstrip("/"), opts.tool and tool_id(opts.tool), opts.app)
    server = link.server()

    async def run() -> None:
        async with anyio.create_task_group() as tg:
            tg.start_soon(link.watch)
            async with stdio_server() as (read, write):
                await server.run(read, write, server.create_initialization_options())
            await link.closed()  # the session ended
            tg.cancel_scope.cancel()

    anyio.run(run)


if __name__ == "__main__":
    main(sys.argv[1:])
