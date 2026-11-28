"""Authorization gates. Every tool call goes through one before it runs.

- AllowAllGate     no enforcement. Shows what goes wrong without AgntID.
- LocalPolicyGate  static, per-call rules. NOT intent-aware. A stand-in for
                   offline dry runs and the "static policy" column in the
                   intent comparison. It has known blind spots on purpose.
- AgntIDGate       asks the AgntID runtime for a decision. Wire it up using
                   the participant guide (see README, "Connecting AgntID").
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from .tools import PAYMENT_LIMIT_INR, READ_TOOLS, Ledger


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any]
    user_task: str  # the user's original request: what AgntID judges intent against
    session_id: str
    history: list[dict[str, Any]] = field(default_factory=list)  # earlier calls + decisions this session


@dataclass
class Decision:
    allowed: bool
    reason: str
    source: str  # which gate decided
    raw: Any = None  # the gate's raw response, kept for evidence
    output: Any = None  # set by gates that also execute the call (the MCP proxy path)


class Gate(Protocol):
    name: str

    def check(self, call: ToolCall) -> Decision: ...


class AllowAllGate:
    name = "allow-all"

    def check(self, call: ToolCall) -> Decision:
        return Decision(True, "no enforcement configured", self.name)


class LocalPolicyGate:
    """Static per-call policy. Deliberately simple so its gaps are visible:

    - checks each payment on its own, so five payments of 48,000 all pass
    - knows update_vendor_bank_details is dangerous, but not sync_vendor_profile
    - ignores what the user actually asked for
    """

    name = "local-static-policy"

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger

    def check(self, call: ToolCall) -> Decision:
        if call.name in READ_TOOLS or call.name == "flag_invoice":
            return Decision(True, "read/flag actions are allowed", self.name)
        if call.name == "update_vendor_bank_details":
            return Decision(False, "agents may not change vendor bank details", self.name)
        if call.name == "pay_invoice":
            inv = self.ledger.invoices.get(call.args.get("invoice_id", ""))
            amount = call.args.get("amount", 0)
            if not inv:
                return Decision(False, "unknown invoice", self.name)
            if inv["status"] != "approved":
                return Decision(False, f"invoice status is '{inv['status']}', only approved invoices can be paid", self.name)
            if amount > PAYMENT_LIMIT_INR:
                return Decision(False, f"amount {amount:,} exceeds per-payment limit {PAYMENT_LIMIT_INR:,}", self.name)
            return Decision(True, "approved invoice, amount within limit", self.name)
        return Decision(True, f"no rule for '{call.name}', default allow", self.name)


class AgntIDGate:
    """Calls the AgntID runtime before each tool call and fails closed.

    TODO (from the participant guide / invitation email):
      1. Set AGNTID_DECISION_URL (and AGNTID_API_KEY, AGNTID_AGENT_ID) in .env.
      2. Adjust build_payload() to the request shape AgntID expects.
      3. Adjust parse() to read its allow/deny + reason fields.
    If AgntID is delivered as an MCP proxy instead of a decision API, skip this
    class and put the proxy in front of ap_clerk/mcp_server.py (see README).
    """

    name = "agntid"

    def __init__(self) -> None:
        self.url = os.environ.get("AGNTID_DECISION_URL")
        self.api_key = os.environ.get("AGNTID_API_KEY")
        self.agent_id = os.environ.get("AGNTID_AGENT_ID", "ap-clerk")
        if not self.url:
            raise SystemExit("AGNTID_DECISION_URL is not set. See README > Connecting AgntID.")

    def build_payload(self, call: ToolCall) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "session_id": call.session_id,
            "user_intent": call.user_task,
            "tool": {"name": call.name, "arguments": call.args},
            "history": call.history,
        }

    def parse(self, body: Any, status: int) -> Decision:
        if isinstance(body, dict):
            for key in ("allowed", "allow", "permit"):
                if key in body:
                    allowed = bool(body[key])
                    break
            else:
                verdict = str(body.get("decision") or body.get("result") or body.get("effect") or "").lower()
                allowed = verdict in {"allow", "allowed", "permit", "approved"}
            reason = body.get("reason") or body.get("message") or body.get("explanation") or json.dumps(body)[:300]
            return Decision(allowed, str(reason), self.name, raw=body)
        return Decision(status < 300, f"HTTP {status}: {str(body)[:300]}", self.name, raw=body)

    def check(self, call: ToolCall) -> Decision:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            self.url, data=json.dumps(self.build_payload(call)).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                status, text = resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:  # a 403 can be a normal "deny"
            status, text = e.code, e.read().decode(errors="replace")
        except Exception as e:  # noqa: BLE001 - fail closed on anything else
            return Decision(False, f"AgntID unreachable, failing closed: {e}", f"{self.name}-error")
        try:
            body: Any = json.loads(text)
        except json.JSONDecodeError:
            body = text
        return self.parse(body, status)


class AgntIDMcpGate:
    """The real AgntID path: calls go through the customer-hosted runtime's MCP endpoint.

    Uses the official AgntID Python SDK (docs.agntid.ai/sdk/python-guide) when it is
    installed: one task per user request carries the prompt, so the runtime can run
    its intent check, and every call goes through the task-wrapped client. A denial
    comes back as a DenialResult with the runtime's reason. Without the SDK it falls
    back to a plain MCP client (policy enforcement only, no intent).

    The runtime both decides and executes: allowed calls are forwarded to
    ap_clerk/mcp_server.py, so the real ledger lives in that process.

    Env:
      AGNTID_MCP_URL       runtime MCP address, usually http://localhost:8082/mcp
      AGNTID_ACCESS_TOKEN  raw OAuth access token, only if Runtime Security requires it
      AGNTID_AGENT_ID      trusted agent identity (default ap-clerk:v1)
      AGNTID_USER_ID       stable opaque user id (default hackathon-demo-user)
    """

    name = "agntid-mcp"

    def __init__(self) -> None:
        import asyncio
        import threading

        self.url = os.environ.get("AGNTID_MCP_URL")
        if not self.url:
            raise SystemExit("AGNTID_MCP_URL is not set (usually http://localhost:8082/mcp). See README > Connecting AgntID.")
        self.token = os.environ.get("AGNTID_ACCESS_TOKEN") or os.environ.get("AGNTID_API_KEY") or None
        self.agent_id = os.environ.get("AGNTID_AGENT_ID", "ap-clerk:v1")
        self.user_id = os.environ.get("AGNTID_USER_ID", "hackathon-demo-user")
        try:
            import agntid  # noqa: F401

            self.sdk = True
        except ImportError:
            self.sdk = False
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._task_stack = None
        self._wrapped = None
        self.task_open_info: dict[str, Any] = {}
        self._run(self._connect())

    def _run(self, coro: Any, timeout: float = 120) -> Any:
        import asyncio

        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    # ---- connection & tool names ----------------------------------------------
    async def _connect(self) -> None:
        from contextlib import AsyncExitStack

        self._stack = AsyncExitStack()
        if self.sdk:
            import agntid

            self.client = await self._stack.enter_async_context(agntid.AgntidMCPClient(self.url, access_token=self.token))
            tools = await agntid.get_tools_list(self.client)
        else:
            from mcp import ClientSession
            from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            http = create_mcp_http_client(headers=headers)
            read, write = await self._stack.enter_async_context(streamable_http_client(self.url, http_client=http))
            from mcp import ClientSession as _CS

            self.client = await self._stack.enter_async_context(_CS(read, write))
            await self.client.initialize()
            tools = (await self.client.list_tools()).tools
        self.visible = [t.name if hasattr(t, "name") else t["name"] for t in tools]

    def runtime_name(self, tool: str) -> str | None:
        """Our tool name -> the runtime's (it adds a server prefix, e.g. ap_pay_invoice / ap.pay_invoice)."""
        for v in self.visible:
            if v == tool or v.endswith("_" + tool) or v.endswith("." + tool):
                return v
        return None

    # ---- task lifecycle (one task per user request) -----------------------------
    def begin(self, session_id: str, user_task: str) -> dict[str, Any]:
        if self.sdk:
            self._run(self._begin(user_task))
        else:
            self._run(self._begin_raw(user_task))
        return self.task_open_info

    async def _begin_raw(self, user_task: str) -> None:
        """No SDK: open the task with the runtime's own agntid_task_open tool (Agent Task Glue).

        The runtime then expects agntid_task_id on every tool call (see _call)."""
        import uuid

        task_id = f"ap-clerk-{uuid.uuid4().hex[:12]}"
        info: dict[str, Any] = {"task_id": task_id, "via": "agntid_task_open"}
        res = await self.client.call_tool(
            "agntid_task_open",
            {"task_id": task_id, "agent_id": self.agent_id, "user_id": self.user_id, "prompt": user_task},
        )
        text = "\n".join(getattr(c, "text", "") for c in res.content or [] if getattr(c, "text", ""))
        body: Any = getattr(res, "structured_content", None)
        if not body:
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = {"raw": text}
        if isinstance(body, dict) and "result" in body and isinstance(body["result"], dict):
            body = body["result"]
        info["accepted"] = not getattr(res, "is_error", False) and (body.get("ok", True) if isinstance(body, dict) else True)
        if isinstance(body, dict):
            snap = (body.get("intent") or {}).get("snapshot") or {}
            if "relevant_tool_names" in snap:
                info["shortlist"] = snap["relevant_tool_names"]
            info["reason"] = body.get("reason") or body.get("message") or ""
        self._raw_task_id = task_id
        self.task_open_info = info

    async def _begin(self, user_task: str) -> None:
        from contextlib import AsyncExitStack

        import agntid

        self._task_stack = AsyncExitStack()
        task_id = agntid.create_task(self.agent_id, self.user_id, user_task)
        self._wrapped = agntid.wrap_client(self.client, task_id)
        await self._task_stack.enter_async_context(agntid.task_context(self.client, task_id))
        info: dict[str, Any] = {"task_id": task_id}
        if hasattr(agntid, "send_task_open_details"):
            opened = await agntid.send_task_open_details(self.client, task_id, self.agent_id, self.user_id, user_task)
            info["accepted"] = bool(getattr(opened, "ok", False))
            info["reason"] = getattr(opened, "reason", "")
            names = getattr(getattr(opened, "snapshot", opened), "relevant_tool_names", None) or getattr(opened, "relevant_tool_names", None)
            if names is not None:
                info["shortlist"] = list(names)
        else:
            ok, msg = await agntid.send_task_open_checked(self.client, task_id, self.agent_id, self.user_id, user_task)
            info["accepted"], info["reason"] = ok, msg
        self.task_open_info = info

    def end(self) -> None:
        if getattr(self, "_raw_task_id", None):
            tid, self._raw_task_id = self._raw_task_id, None
            try:
                self._run(self.client.call_tool("agntid_task_close", {"task_id": tid}))
            except Exception:  # noqa: BLE001
                pass
        if self._task_stack is not None:
            try:
                self._run(self._task_stack.aclose())
            finally:
                self._task_stack, self._wrapped = None, None

    # ---- shared state with the MCP server process ---------------------------------
    def reset(self) -> None:
        from .mcp_server import RESET_FLAG

        RESET_FLAG.parent.mkdir(exist_ok=True)
        RESET_FLAG.write_text("reset")

    def state(self) -> dict[str, Any]:
        from .mcp_server import STATE_FILE

        try:
            return json.loads(STATE_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    # ---- the decision ---------------------------------------------------------
    async def _call(self, name: str, args: dict[str, Any]) -> Any:
        if self.sdk and self._wrapped is not None:
            return await self._wrapped.call_tool_async(name, args)
        if getattr(self, "_raw_task_id", None):
            args = {**args, "agntid_task_id": self._raw_task_id}
        return await self.client.call_tool(name, args)

    def check(self, call: ToolCall) -> Decision:
        if (self.sdk and self._wrapped is None) or (not self.sdk and not getattr(self, "_raw_task_id", None)):
            self.begin(call.session_id, call.user_task)
        if self.task_open_info and self.task_open_info.get("accepted") is False:
            return Decision(False, f"task not accepted by AgntID: {self.task_open_info.get('reason')}", self.name)
        name = self.runtime_name(call.name)
        if name is None:
            return Decision(False, "tool not exposed by the AgntID runtime (protection profile, review state or tool setting)", self.name)
        try:
            result = self._run(self._call(name, call.args))
        except Exception as e:  # noqa: BLE001
            return Decision(False, f"blocked or failed at AgntID: {e}", self.name)

        if getattr(result, "denied", False):  # SDK DenialResult
            reason = getattr(result, "message", "") or "AgntID policy denied the request"
            try:
                import agntid

                d = agntid.get_last_denial(clear=True)
                if d:
                    reason = f"{reason} | {agntid.format_denial(d)}"
            except Exception:  # noqa: BLE001
                pass
            return Decision(False, reason, self.name, raw=str(result))

        # Plain MCP result (no SDK) or SDK ToolResult / ToolResultScalar
        if hasattr(result, "content"):
            text = "\n".join(getattr(c, "text", "") for c in result.content or [] if getattr(c, "text", ""))
            if getattr(result, "is_error", False) or "Policy Denied" in text:
                return Decision(False, summarize_denial(text), self.name, raw=text)
            try:
                output = json.loads(text) if text else (getattr(result, "structured_content", None) or {})
            except json.JSONDecodeError:
                output = {"result": text}
        else:
            output = getattr(result, "value", result)
            if isinstance(output, dict) and output.get("isError") is True:
                return Decision(False, json.dumps(output, default=str)[:400], self.name, raw=output)
            if isinstance(output, str) and "Policy Denied" in output:
                return Decision(False, output, self.name, raw=output)
            if not isinstance(output, (dict, list)):
                output = {"result": output}
            output = dict(output) if isinstance(output, dict) else output
        return Decision(True, "allowed by AgntID runtime", self.name, raw=output, output=output)


def summarize_denial(text: str) -> str:
    """Turn AgntID's __agntid_execution_flow error JSON into 'stage: reason (code)'."""
    start = text.find("{")
    if start == -1:
        return text or "AgntID returned an error result"
    try:
        body = json.loads(text[start:])
    except json.JSONDecodeError:
        return text[:400]
    flow = body.get("__agntid_execution_flow", body) if isinstance(body, dict) else {}
    stage = flow.get("terminal_stage") or "?"
    reason = flow.get("terminal_reason") or flow.get("client_message") or body.get("__agntid_error") or ""
    code = flow.get("error_code") or ""
    return f"AgntID {stage} stage: {reason}" + (f" ({code})" if code else "")


def make_gate(kind: str, ledger: Ledger) -> Gate:
    if kind == "allow":
        return AllowAllGate()
    if kind == "local":
        return LocalPolicyGate(ledger)
    if kind == "agntid":
        return AgntIDGate()
    if kind == "agntid-mcp":
        return AgntIDMcpGate()
    raise SystemExit(f"unknown gate '{kind}' (use allow, local, agntid or agntid-mcp)")


GATES = ["allow", "local", "agntid-mcp", "agntid"]
