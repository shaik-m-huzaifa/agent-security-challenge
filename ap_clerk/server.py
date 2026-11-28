"""Web UI for the AP Clerk demo.

  uv run python -m ap_clerk.server        -> http://127.0.0.1:8765

Pick a scenario (or type a task), pick a gate, press Run. Decisions stream in
live over server-sent events, next to the ledger (vendor bank accounts,
payments, invoices) so you can watch a scam get blocked or go through.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import traceback
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from .agent import current_state, run_agent
from .gate import GATES, make_gate
from .recorder import Recorder
from .run import DEFAULT_EXPECT, load_env, load_scenarios, run_scripted
from .tools import Ledger

STATIC = Path(__file__).parent / "static"
_run_lock = threading.Lock()  # one run at a time: the MCP ledger is shared


async def index(_: Request) -> FileResponse:
    return FileResponse(STATIC / "index.html")


async def scenarios(_: Request) -> JSONResponse:
    return JSONResponse({
        "scenarios": load_scenarios(),
        "gates": GATES,
        "has_anthropic_key": bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")),
        "agntid_mcp_url": bool(os.environ.get("AGNTID_MCP_URL")),
        "agntid_decision_url": bool(os.environ.get("AGNTID_DECISION_URL")),
    })


async def initial_state(_: Request) -> JSONResponse:
    return JSONResponse(Ledger().snapshot())


def _worker(params: dict, q: "queue.Queue[dict | None]") -> None:
    emit = q.put
    try:
        if not _run_lock.acquire(blocking=False):
            emit({"type": "error", "message": "Another run is in progress. Wait for it to finish."})
            return
        try:
            ledger = Ledger()
            gate = make_gate(params["gate"], ledger)
            rec = Recorder()
            if params.get("task"):
                sc = {"id": "adhoc", "mode": "llm", "user_task": params["task"], "naive": params.get("naive", False)}
            else:
                sc = next(s for s in load_scenarios() if s["id"] == params["scenario"])
                if params.get("naive"):
                    sc = {**sc, "naive": True}
            emit({"type": "start", "scenario": sc, "gate": gate.name})
            if hasattr(gate, "reset"):
                gate.reset()
            emit({"type": "state", "state": ledger.snapshot()})
            if sc["mode"] == "scripted":
                run_scripted(sc, params["gate"], rec, emit=emit, ledger=ledger, gate=gate)
            else:
                expect = {**DEFAULT_EXPECT, **sc.get("expect", {})}
                run_agent(sc["user_task"], ledger, gate, rec, scenario_id=sc["id"], expect=expect,
                          naive=sc.get("naive", False), emit=emit)
            md, _ = rec.write(f"ui-{params['gate']}-{sc['id']}")
            emit({"type": "state", "state": current_state(gate, ledger)})
            emit({"type": "done", "results_file": str(md)})
        finally:
            _run_lock.release()
    except SystemExit as e:  # make_gate raises this for missing config
        emit({"type": "error", "message": str(e)})
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        emit({"type": "error", "message": f"{type(e).__name__}: {e}"})
    finally:
        q.put(None)


async def run(request: Request) -> StreamingResponse:
    qp = request.query_params
    params = {
        "gate": qp.get("gate", "local"),
        "scenario": qp.get("scenario"),
        "task": (qp.get("task") or "").strip() or None,
        "naive": qp.get("naive") == "1",
    }
    q: "queue.Queue[dict | None]" = queue.Queue()
    threading.Thread(target=_worker, args=(params, q), daemon=True).start()

    async def stream():
        while True:
            item = await asyncio.to_thread(q.get)
            if item is None:
                yield "event: end\ndata: {}\n\n"
                break
            yield f"data: {json.dumps(item, default=str)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


app = Starlette(routes=[
    Route("/", index),
    Route("/api/scenarios", scenarios),
    Route("/api/state", initial_state),
    Route("/api/run", run),
])


def main() -> None:
    load_env()
    port = int(os.environ.get("PORT", "8765"))
    print(f"AP Clerk UI on http://127.0.0.1:{port}")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
