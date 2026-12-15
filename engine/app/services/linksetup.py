"""Adding Pantheon to the user's own tools (services/linked.py): its MCP server
(app/mcplink.py) is all a tool needs, so this is mostly the command or entry to add it, and
adding it for them when they ask.

- Claude Code: ``claude mcp add --scope user``; optionally also HTTP hooks in
  ~/.claude/settings.json, so a message from Pantheon reaches a reply in progress.
- Codex: an ``[mcp_servers.pantheon]`` table in ~/.codex/config.toml.
- Anything else: the same server as an ``mcpServers`` entry, or the URL of /mcp.

Their files are only changed on the user's click, with a backup made first, and only
Pantheon's own entries are added or taken out: everything else in them stays as it was.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any

from app.core.config import settings

HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse",
               "PostToolUseFailure", "Notification", "Stop", "StopFailure", "SubagentStart",
               "SubagentStop", "PreCompact", "SessionEnd")
HOOK_PATH = "/api/v1/linked/hook/"
SERVER = "pantheon"


class SetupError(RuntimeError):
    pass


def base_url() -> str:
    return f"http://127.0.0.1:{settings.port}"


def app_path() -> Path | None:
    """The installed Pantheon app (runtime/engine is this engine), for pantheon_open."""
    engine = Path(__file__).resolve().parents[2]
    exe = engine.parent.parent / ("pantheon-studio.exe" if sys.platform == "win32"
                                  else "pantheon-studio")
    return exe if engine.parent.name == "runtime" and exe.is_file() else None


def relay() -> list[str]:
    """The command that starts Pantheon's MCP server: the same for every tool."""
    script = Path(__file__).resolve().parents[1] / "mcplink.py"
    app = app_path()
    python = sys.executable.removeprefix(r"\\?" + "\\")  # Windows' long-path form
    return [python, "-I", str(script), "--url", base_url(),
            *(["--app", str(app)] if app else [])]


def claude_settings_path() -> Path:
    return Path.home() / ".claude" / "settings.json"


def claude_user_path() -> Path:
    """Where ``claude mcp add --scope user`` keeps its servers."""
    return Path.home() / ".claude.json"


def codex_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


# --- what to add --------------------------------------------------------------------------


def claude_hooks() -> dict[str, list[dict[str, Any]]]:
    url = base_url() + HOOK_PATH + "claude-code"
    return {e: [{"hooks": [{"type": "http", "url": url, "timeout": 5}]}] for e in HOOK_EVENTS}


def _toml_str(s: str) -> str:
    return json.dumps(s)  # a JSON string is a valid TOML basic string


def codex_table() -> str:
    """The MCP server's table for ~/.codex/config.toml."""
    cmd = relay()
    return (f"[mcp_servers.{SERVER}]\ncommand = {_toml_str(cmd[0])}\n"
            f"args = [{', '.join(_toml_str(a) for a in cmd[1:])}]\n")


def setup_info() -> dict[str, Any]:
    """Everything the Settings panel shows, for doing it by hand or in another tool."""
    cmd = relay()
    return {
        "url": base_url(),
        "claude": {
            "connected": claude_connected(),
            "steer": claude_steer(),
            "mcpCommand": "claude mcp add --scope user pantheon -- " +
                          " ".join(_quote(a) for a in cmd),
            "hooks": {"hooks": claude_hooks()},
        },
        "codex": {"connected": codex_connected(), "toml": codex_table()},
        "other": {"mcpServers": {SERVER: {"command": cmd[0], "args": cmd[1:]}},
                  "http": base_url() + "/mcp?tool=<your tool>&folder=<your project folder>"},
    }


def _quote(arg: str) -> str:
    return f'"{arg}"' if re.search(r"[\s\"']", arg) else arg


# --- Claude Code --------------------------------------------------------------------------


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except ValueError as e:
        raise SetupError(f"{path} isn't valid JSON ({e}); fix it first") from None
    if not isinstance(data, dict):
        raise SetupError(f"{path} isn't a JSON object")
    return data


def _ours(group: Any) -> bool:
    return isinstance(group, dict) and any(
        isinstance(h, dict) and HOOK_PATH in str(h.get("url") or "")
        for h in group.get("hooks") or [])


def _without_ours(hooks: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for event, groups in hooks.items():
        kept = [g for g in groups if not _ours(g)] if isinstance(groups, list) else groups
        if kept != []:
            out[event] = kept
    return out


def _backup(path: Path) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".pantheon-backup"))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".pantheon-tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def claude_connected() -> bool:
    """Pantheon's MCP server is in Claude Code's user settings (~/.claude.json)."""
    try:
        servers = _read_json(claude_user_path()).get("mcpServers") or {}
    except SetupError:
        return False
    return isinstance(servers, dict) and SERVER in servers


def claude_steer() -> bool:
    """Pantheon's hooks are in Claude Code's settings."""
    try:
        hooks = _read_json(claude_settings_path()).get("hooks") or {}
    except SetupError:
        return False
    return any(_ours(g) for groups in hooks.values() if isinstance(groups, list)
               for g in groups)


async def _claude(*args: str) -> tuple[int, str]:
    exe = shutil.which("claude")
    if exe is None:
        return 127, "the claude command isn't on PATH"
    proc = await asyncio.create_subprocess_exec(
        exe, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
    except TimeoutError:
        proc.kill()
        return 124, "claude didn't answer in time"
    return proc.returncode or 0, out.decode(errors="replace").strip()


def _set_hooks(on: bool) -> str | None:
    """Add or take out Pantheon's hooks, leaving the user's own; a note if it changed."""
    path = claude_settings_path()
    data = _read_json(path)
    had = claude_steer()
    hooks = _without_ours(data.get("hooks") or {})
    if on:
        for event, groups in claude_hooks().items():
            hooks[event] = [*hooks.get(event, []), *groups]
    if not on and not had:
        return None
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    _backup(path)
    _write(path, json.dumps(data, indent=2) + "\n")
    return (f"{'Added Pantheon' if on else 'Took Pantheon'}'s hooks "
            f"{'to' if on else 'out of'} {path} (backup: {path.name}.pantheon-backup).")


async def connect_claude(steer: bool = False) -> dict[str, Any]:
    await _claude("mcp", "remove", "--scope", "user", SERVER)  # an older entry, if any
    code, out = await _claude("mcp", "add", "--scope", "user", SERVER, "--", *relay())
    notes = ["Added Pantheon to Claude Code (an MCP server, for all your projects)."
             if code == 0 else f"Couldn't add Pantheon to Claude Code ({out[:300]}). Run "
             f"this yourself: {setup_info()['claude']['mcpCommand']}"]
    note = _set_hooks(steer)
    if note:
        notes.append(note)
    notes.append("New sessions show here; restart open ones. Ask a session to "
                 "\"open Pantheon\" to see it.")
    return {"ok": code == 0, "notes": notes}


async def disconnect_claude() -> dict[str, Any]:
    note = _set_hooks(False)
    code, _ = await _claude("mcp", "remove", "--scope", "user", SERVER)
    return {"ok": True, "notes": (["Took Pantheon out of Claude Code."] if code == 0 else []) +
            ([note] if note else [])}


# --- Codex ----------------------------------------------------------------------------------

_TABLE = re.compile(rf"(?ms)^\[mcp_servers\.{SERVER}\]\s*\n.*?(?=^\[|\Z)")


def codex_connected() -> bool:
    path = codex_config_path()
    return path.exists() and bool(_TABLE.search(path.read_text(encoding="utf-8")))


def _codex_text() -> str:
    path = codex_config_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SetupError(f"{path} isn't valid TOML ({e}); fix it first") from None
    return text


async def connect_codex() -> dict[str, Any]:
    path = codex_config_path()
    text = _TABLE.sub("", _codex_text()).rstrip()
    text = (text + "\n\n" + codex_table()).lstrip()
    tomllib.loads(text)  # never write a file Codex can't read
    _backup(path)
    _write(path, text)
    return {"ok": True, "notes": [
        f"Added Pantheon to {path} (backup: {path.name}.pantheon-backup).",
        "New Codex sessions show here; restart open ones. Ask a session to \"open "
        "Pantheon\" to see it."]}


async def disconnect_codex() -> dict[str, Any]:
    path = codex_config_path()
    if not path.exists():
        return {"ok": True, "notes": []}
    text = _TABLE.sub("", _codex_text())
    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
    tomllib.loads(text)
    _backup(path)
    _write(path, text)
    return {"ok": True, "notes": ["Took Pantheon out of Codex's settings."]}


CONNECT = {"claude-code": (connect_claude, disconnect_claude),
           "codex": (connect_codex, disconnect_codex)}
