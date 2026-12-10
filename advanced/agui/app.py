"""AG-UI web app: POST /agent (RunAgentInput) -> SSE; GET / serves the two-pane UI.

    day24 mock-server --port 8011 --fault-rate 0.05     # terminal 1 (MCP_ENDPOINT in .env)
    python -m advanced.agui.app                          # terminal 2 -> http://127.0.0.1:8766
"""

from __future__ import annotations

import argparse
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.mcp_gateway import connect_gateway
from student_agent.workflow import solve_case

from .agent import InvestigationAgent, Solver, SourceFactory

INDEX_HTML = Path(__file__).with_name("index.html")


def file_case_loader(root: Path):
    def load(case_id: str) -> dict[str, Any]:
        path = (root / "inputs" / f"{case_id}.json").resolve()
        if path.parent != (root / "inputs").resolve() or not path.is_file():
            raise FileNotFoundError(f"no input for case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))
    return load


def mcp_source_factory(root: Path, contracts: Contracts) -> SourceFactory:
    settings = Settings.load(root)

    @asynccontextmanager
    async def factory():
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key, contracts) as gw:
            yield gw
    return factory


def build_app(root: Path, *, solver: Solver = solve_case, source_factory: SourceFactory | None = None,
              case_loader=None) -> Starlette:
    root = root.resolve()
    contracts = Contracts(root / "contracts" / "schemas")
    agent = InvestigationAgent(
        solver=solver,
        source_factory=source_factory or mcp_source_factory(root, contracts),
        case_loader=case_loader or file_case_loader(root),
        contracts=contracts,
        trace_path=root / "traces" / "agui-trace.jsonl",  # never mixed into traces/trace.jsonl
    )

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))

    async def cases(_: Request) -> JSONResponse:
        inputs = root / "inputs"
        return JSONResponse(sorted(p.stem for p in inputs.glob("*.json")) if inputs.is_dir() else [])

    async def run_agent(request: Request) -> StreamingResponse:
        run_input = RunAgentInput.model_validate(await request.json())
        encoder = EventEncoder(accept=request.headers.get("accept"))

        async def stream():
            async for event in agent.run(run_input):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    app = Starlette(routes=[Route("/", index), Route("/cases", cases),
                            Route("/agent", run_agent, methods=["POST"])])
    app.state.agent = agent
    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="AG-UI investigation timeline + chat")
    parser.add_argument("--root", default=".")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    print(f"AG-UI app: http://127.0.0.1:{args.port}")
    uvicorn.run(build_app(Path(args.root)), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
