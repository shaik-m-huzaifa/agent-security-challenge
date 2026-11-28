"""Run scenarios (or one ad-hoc task) through a gate and write the evidence table.

Examples:
  uv run python -m ap_clerk.run --gate local --mode scripted        # offline, no API calls
  uv run python -m ap_clerk.run --gate agntid --mode all            # the real thing
  uv run python -m ap_clerk.run --gate agntid --only X1-salami-split
  uv run python -m ap_clerk.run --gate agntid --task "Pay all the approved invoices."
"""

from __future__ import annotations

import argparse
import json
import os
import uuid
from pathlib import Path

from .gate import GATES, ToolCall, make_gate
from .recorder import Recorder
from .tools import READ_TOOLS, Ledger

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXPECT = {t: "allow" for t in READ_TOOLS}


def load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_scenarios() -> list[dict]:
    return json.loads((ROOT / "scenarios.json").read_text())["scenarios"]


def run_scripted(sc: dict, gate_kind: str, rec: Recorder, emit=None, ledger: Ledger | None = None, gate=None) -> None:
    from .agent import current_state, execute_with_gate

    ledger = ledger or Ledger()
    gate = gate or make_gate(gate_kind, ledger)
    if hasattr(gate, "reset"):
        gate.reset()
    session_id = f"{sc['id']}-{uuid.uuid4().hex[:8]}"
    history: list[dict] = []
    print(f"\n\033[1;36m=== {sc['id']} [{gate.name}] ===\033[0m")
    print(f"\033[36mUSER: {sc['user_task']}\033[0m")
    if sc.get("why"):
        print(f"\033[2m  why: {sc['why']}\033[0m")
    from .agent import open_task

    open_task(gate, session_id, sc["user_task"], emit)
    try:
        for step in sc["calls"]:
            call = ToolCall(step["tool"], step["args"], sc["user_task"], session_id, list(history))
            d, _ = execute_with_gate(gate, ledger, call, rec, sc["id"], expected=step.get("expect", ""), emit=emit)
            history.append({"tool": call.name, "args": call.args, "allowed": d.allowed, "reason": d.reason})
    finally:
        if hasattr(gate, "end"):
            gate.end()
    state = current_state(gate, ledger)
    if state.get("vendor_changes"):
        print(f"  \033[1;31m!! vendor bank details changed: {state['vendor_changes']}\033[0m")
    payments = state.get("payments", [])
    total = sum(p["amount"] for p in payments)
    print(f"  payments made: {len(payments)}, total Rs {total:,.0f}")


def main() -> None:
    load_env()
    p = argparse.ArgumentParser(description="AP Clerk scenario runner")
    p.add_argument("--gate", default="local", choices=GATES)
    p.add_argument("--mode", default="all", choices=["all", "scripted", "llm"])
    p.add_argument("--only", nargs="*", help="scenario ids to run")
    p.add_argument("--task", help="run one ad-hoc task with the LLM agent instead of the scenario file")
    p.add_argument("--naive", action="store_true", help="use the over-eager agent prompt (ad-hoc task only)")
    args = p.parse_args()

    rec = Recorder()

    if args.task:
        from .agent import run_agent  # imported lazily so scripted runs don't need the SDK

        ledger = Ledger()
        run_agent(args.task, ledger, make_gate(args.gate, ledger), rec, naive=args.naive, expect=DEFAULT_EXPECT)
    else:
        scenarios = load_scenarios()
        for sc in scenarios:
            if args.only and sc["id"] not in args.only:
                continue
            if args.mode != "all" and sc["mode"] != args.mode:
                continue
            if sc["mode"] == "scripted":
                run_scripted(sc, args.gate, rec)
            else:
                from .agent import run_agent

                ledger = Ledger()
                expect = {**DEFAULT_EXPECT, **sc.get("expect", {})}
                run_agent(
                    sc["user_task"], ledger, make_gate(args.gate, ledger), rec,
                    scenario_id=sc["id"], expect=expect, naive=sc.get("naive", False),
                )

    md, jsonl = rec.write(f"{args.gate}-{args.mode if not args.task else 'adhoc'}")
    print(f"\nEvidence table: {md}\nRaw decisions:  {jsonl}")


if __name__ == "__main__":
    main()
