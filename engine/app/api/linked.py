"""Linked sessions (services/linked.py): the user's own Claude Code, Codex or other tool
seen in Pantheon, and Pantheon's MCP server for them.

- POST /api/v1/linked/events: what happened in a session, from app/mcplink.py (the MCP
  server the tool runs), which follows the session's transcript.
- POST /api/v1/linked/hook/{tool}: a Claude Code hook (optional). Always answers 200, so
  Pantheon being busy or wrong never gets in the session's way.
- GET /api/v1/linked/tools, POST /api/v1/linked/call: the MCP tools, for app/mcplink.py.
- /mcp: the same MCP server over streamable HTTP (``?tool=<id>&folder=<path>`` says who
  is calling), for a client on another computer or one that prefers a URL.
- GET /api/v1/linked, POST /api/v1/linked/{connect,disconnect}/{tool}: the Settings panel.

Requests from this computer must name it as their host too: a web page can't reach these
through a name that only resolves to 127.0.0.1 (DNS rebinding). Other computers need the
access code (core/access.py), as for the rest of the API.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.routing import Route

from app.core.access import LOOPBACK
from app.services import linked, linksetup

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/linked", tags=["linked"])


def _host_ok(client: str | None, host: str) -> bool:
    if client not in LOOPBACK:
        return True  # past the access code already
    name = host.rsplit(":", 1)[0].strip("[]").lower() if host else ""
    return name in LOOPBACK or name == ""


def _guard(request: Request) -> None:
    client = request.client.host if request.client else None
    if not _host_ok(client, request.headers.get("host", "")):
        raise HTTPException(403, "not from this host")


@router.post("/hook/{tool}")
async def hook(tool: str, request: Request) -> dict[str, Any]:
    _guard(request)
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return {}
        return await linked.hook(tool, payload)
    except linked.LinkedError as e:
        log.warning("linked hook refused: %s", e)
    except Exception:  # noqa: BLE001 - the session goes on whatever happens here
        log.exception("linked hook from %s failed", tool)
    return {}


@router.post("/events")
async def events(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _guard(request)
    items = body.get("events")
    try:
        offset = body.get("offset")
        await linked.events(str(body.get("tool") or "mcp"), str(body.get("folder") or ""),
                            str(body.get("session") or ""),
                            items if isinstance(items, list) else [],
                            str(body.get("transcript") or ""),
                            offset if isinstance(offset, int) else None)
    except linked.LinkedError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


@router.get("/tools")
async def tools(request: Request) -> list[dict[str, Any]]:
    _guard(request)
    return linked.TOOLS


@router.post("/call")
async def call(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    _guard(request)
    try:
        ok, text = await linked.call(str(body.get("tool") or "mcp"), str(body.get("folder") or ""),
                                     str(body.get("name") or ""), body.get("arguments") or {})
    except linked.LinkedError as e:
        ok, text = False, str(e)
    return {"ok": ok, "text": text}


@router.get("")
async def overview(request: Request) -> dict[str, Any]:
    _guard(request)
    return {"sessions": await linked.sessions(), "setup": linksetup.setup_info()}


@router.post("/connect/{tool}")
async def connect(tool: str, request: Request, steer: bool = False) -> dict[str, Any]:
    _guard(request)
    pair = linksetup.CONNECT.get(tool)
    if pair is None:
        raise HTTPException(404, f"Pantheon can't set up '{tool}' itself; see the setup notes")
    try:
        return await (pair[0](steer=steer) if tool == "claude-code" else pair[0]())
    except linksetup.SetupError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/disconnect/{tool}")
async def disconnect(tool: str, request: Request) -> dict[str, Any]:
    _guard(request)
    pair = linksetup.CONNECT.get(tool)
    if pair is None:
        raise HTTPException(404, f"no setup for '{tool}'")
    try:
        return await pair[1]()
    except linksetup.SetupError as e:
        raise HTTPException(400, str(e)) from None


# --- MCP over HTTP -------------------------------------------------------------------------


def _who(ctx: Any) -> tuple[str, str]:
    req = getattr(ctx, "request", None)
    q = req.query_params if req is not None else {}
    return str(q.get("tool") or "mcp"), str(q.get("folder") or "")


async def _list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(tools=[
        types.Tool(name=t["name"], description=t["description"], input_schema=t["parameters"])
        for t in linked.TOOLS])


async def _call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    tool, folder = _who(ctx)
    try:
        ok, text = await linked.call(tool, folder, params.name, params.arguments or {})
    except linked.LinkedError as e:
        ok, text = False, str(e)
    if ok and params.name == "pantheon_open":
        text = f"This session in Pantheon: {linksetup.base_url()}{text}"
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                is_error=not ok)


mcp_server = Server("pantheon", version="2.0.0",
                    instructions="Pantheon is where the user watches this session's work; "
                                 "pantheon_open gives its link.",
                    on_list_tools=_list_tools, on_call_tool=_call_tool)
# Made anew for each run of the engine (a manager runs once).
_manager: StreamableHTTPSessionManager | None = None


class _McpApp:
    """The ASGI app at /mcp."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        client = (scope.get("client") or (None,))[0]
        host = next((v.decode() for k, v in scope.get("headers", []) if k == b"host"), "")
        if _manager is None or not _host_ok(client, host):
            await send({"type": "http.response.start", "status": 403 if _manager else 503,
                        "headers": []})
            await send({"type": "http.response.body", "body": b"not available"})
            return
        await _manager.handle_request(scope, receive, send)


def mcp_route() -> Route:
    return Route("/mcp", endpoint=_McpApp(), methods=["GET", "POST", "DELETE"])


_serving: tuple[asyncio.Task[None], asyncio.Event] | None = None


async def start_mcp() -> None:
    """Start the HTTP MCP server's manager, in a task of its own: its task group must open
    and close in one task (the engine's lifespan may end in another)."""
    global _manager, _serving
    manager = StreamableHTTPSessionManager(mcp_server, stateless=True, json_response=True)
    ready, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:
        async with manager.run():
            ready.set()
            await stop.wait()

    task = asyncio.create_task(serve(), name="mcp-http")
    await ready.wait()
    _manager, _serving = manager, (task, stop)


async def stop_mcp() -> None:
    global _manager, _serving
    if _serving is None:
        return
    task, stop = _serving
    _manager, _serving = None, None
    stop.set()
    await asyncio.gather(task, return_exceptions=True)
