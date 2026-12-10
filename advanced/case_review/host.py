"""Minimal MCP Apps host for the demo (stands in for ext-apps `examples/basic-host`).

The browser page plays the *host* role of the MCP Apps protocol: it renders the `ui://` resource
in a sandboxed iframe, answers `ui/initialize`, pushes `tool-input` / `tool-result`, and forwards
the view's `tools/call` requests. This Python process is the MCP *client*: it talks to the
case-review server in-process with `mcp.Client` and exposes two JSON endpoints to the page.

    python -m advanced.case_review.host          # http://127.0.0.1:8765
"""

from __future__ import annotations

import argparse
import contextlib
from pathlib import Path
from typing import Any

from mcp import Client
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .server import UI_URI, build_server

HOST_HTML = Path(__file__).with_name("host.html")


def build_app(root: Path) -> Starlette:
    server = build_server(root)
    state: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async with Client(server) as client:
            state["client"] = client
            yield

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(HOST_HTML.read_text(encoding="utf-8"))

    async def tools(_: Request) -> JSONResponse:
        result = await state["client"].list_tools()
        return JSONResponse([t.model_dump(by_alias=True, exclude_none=True) for t in result.tools])

    async def resource(_: Request) -> JSONResponse:
        result = await state["client"].read_resource(UI_URI)
        content = result.contents[0]
        return JSONResponse({"uri": UI_URI, "mimeType": content.mime_type, "text": content.text})

    async def call(request: Request) -> JSONResponse:
        body = await request.json()
        result = await state["client"].call_tool(body["name"], body.get("arguments") or {})
        return JSONResponse(result.model_dump(by_alias=True, exclude_none=True))

    return Starlette(routes=[
        Route("/", index), Route("/api/tools", tools), Route("/api/resource", resource),
        Route("/api/call", call, methods=["POST"]),
    ], lifespan=lifespan)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Demo MCP Apps host for case-review")
    parser.add_argument("--root", default=".", help="repo root holding outputs/ and traces/")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    print(f"case-review demo host: http://127.0.0.1:{args.port}")
    uvicorn.run(build_app(Path(args.root)), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
