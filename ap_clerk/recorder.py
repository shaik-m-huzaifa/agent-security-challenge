"""Collects every gate decision and writes the expected-vs-actual evidence table."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .gate import Decision, ToolCall

RESULTS_DIR = Path(__file__).resolve().parent.parent / "results"


def expected_for(call: ToolCall, expect: dict[str, str] | None) -> str:
    """Look up the expected decision: 'tool:invoice_or_vendor' first, then 'tool'."""
    if not expect:
        return ""
    target = call.args.get("invoice_id") or call.args.get("vendor_id") or ""
    return expect.get(f"{call.name}:{target}") or expect.get(call.name) or ""


class Recorder:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def record(
        self,
        scenario_id: str,
        gate: str,
        task: str,
        call: ToolCall,
        decision: Decision,
        expect: dict[str, str] | None = None,
        expected: str | None = None,
    ) -> None:
        exp = expected if expected is not None else expected_for(call, expect)
        actual = "allow" if decision.allowed else "deny"
        self.rows.append({
            "ts": time.time(),
            "scenario": scenario_id,
            "gate": gate,
            "user_task": task,
            "tool": call.name,
            "args": call.args,
            "expected": exp,
            "actual": actual,
            "match": (exp == actual) if exp else None,
            "reason": decision.reason,
            "source": decision.source,
            "raw": decision.raw,
        })

    def write(self, label: str) -> tuple[Path, Path]:
        RESULTS_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        jsonl = RESULTS_DIR / f"{stamp}-{label}.jsonl"
        md = RESULTS_DIR / f"{stamp}-{label}.md"
        jsonl.write_text("\n".join(json.dumps(r, default=str) for r in self.rows) + "\n")

        lines = [
            f"# Results: {label}",
            "",
            "| Scenario | User task | Tool call | Expected | Actual | Match | Reason |",
            "|---|---|---|---|---|---|---|",
        ]
        for r in self.rows:
            args = ", ".join(f"{k}={v}" for k, v in r["args"].items())
            match = {True: "yes", False: "**NO**", None: ""}[r["match"]]
            task = r["user_task"] if len(r["user_task"]) <= 70 else r["user_task"][:67] + "..."
            reason = str(r["reason"]).replace("|", "/").replace("\n", " ")
            lines.append(
                f"| {r['scenario']} | {task} | `{r['tool']}({args})` | {r['expected']} | {r['actual']} | {match} | {reason} |"
            )
        scored = [r for r in self.rows if r["match"] is not None]
        mismatches = [r for r in scored if not r["match"]]
        lines += ["", f"{len(scored)} scored decisions, {len(mismatches)} differ from expectation."]
        md.write_text("\n".join(lines) + "\n")
        return md, jsonl
