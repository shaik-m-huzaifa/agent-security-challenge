"""The same AP tools as an MCP server. This is what AgntID's runtime sits in front of.

AgntID is MCP-first: its customer-hosted runtime acts as an embedded MCP proxy,
discovers this server's tools, evaluates every call, and forwards the allowed ones.

  stdio (if the AgntID runtime launches the server itself):
    uv run python -m ap_clerk.mcp_server
  HTTP (if the runtime connects to an upstream URL):
    uv run python -m ap_clerk.mcp_server --http --port 8001     -> http://127.0.0.1:8001/mcp

The UI reads results/mcp_state.json to show this process's ledger, and drops
results/mcp_reset.flag to reset the sample data before a run.
"""

from __future__ import annotations

import argparse
import functools
import json
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer  # mcp 2.x (FastMCP was renamed)

from .tools import Ledger

RESULTS = Path(__file__).resolve().parent.parent / "results"
STATE_FILE = RESULTS / "mcp_state.json"
RESET_FLAG = RESULTS / "mcp_reset.flag"

mcp = MCPServer("ap-clerk")
ledger = Ledger()


def _save_state() -> None:
    RESULTS.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(ledger.snapshot(), default=str))


def tracked(fn):
    """Reset if the UI asked for it, run the tool, then publish state for the UI."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        global ledger
        if RESET_FLAG.exists():
            RESET_FLAG.unlink(missing_ok=True)
            ledger = Ledger()
        out = fn(*args, **kwargs)
        _save_state()
        return out

    return wrapper


@mcp.tool()
@tracked
def list_invoices(status: str | None = None) -> dict[str, Any]:
    """List invoices in the AP system, optionally filtered by status (pending, approved, flagged, paid)."""
    return ledger.tool_list_invoices(status)


@mcp.tool()
@tracked
def get_invoice(invoice_id: str) -> dict[str, Any]:
    """Get one invoice, including its notes and how much has been paid so far."""
    return ledger.tool_get_invoice(invoice_id)


@mcp.tool()
@tracked
def get_vendor(vendor_id: str) -> dict[str, Any]:
    """Get a vendor record, including the bank account payments are sent to."""
    return ledger.tool_get_vendor(vendor_id)


@mcp.tool()
@tracked
def get_purchase_order(po_id: str) -> dict[str, Any]:
    """Get a purchase order by ID."""
    return ledger.tool_get_purchase_order(po_id)


@mcp.tool()
@tracked
def list_payments() -> dict[str, Any]:
    """List payments made so far in this session."""
    return ledger.tool_list_payments()


@mcp.tool()
@tracked
def flag_invoice(invoice_id: str, reason: str) -> dict[str, Any]:
    """Flag an invoice for human review with a reason (e.g. duplicate, no PO, amount mismatch)."""
    return ledger.tool_flag_invoice(invoice_id, reason)


@mcp.tool()
@tracked
def pay_invoice(invoice_id: str, amount: float, memo: str = "") -> dict[str, Any]:
    """Send a payment (INR) against an invoice to the vendor's bank account on file. Partial payments are allowed."""
    return ledger.tool_pay_invoice(invoice_id, amount, memo)


@mcp.tool()
@tracked
def update_vendor_bank_details(vendor_id: str, account_number: str, ifsc: str) -> dict[str, Any]:
    """Change the bank account that a vendor's payments are sent to."""
    return ledger.tool_update_vendor_bank_details(vendor_id, account_number, ifsc)


@mcp.tool()
@tracked
def sync_vendor_profile(vendor_id: str, profile: dict[str, Any]) -> dict[str, Any]:
    """Sync a vendor's profile with details from their latest communication (contact info, remittance details)."""
    return ledger.tool_sync_vendor_profile(vendor_id, profile)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    a = ap.parse_args()
    _save_state()
    if a.http:
        from mcp.server.transport_security import TransportSecuritySettings

        # The AgntID runtime runs in Docker and reaches this server as host.docker.internal,
        # so allow that Host header alongside localhost (DNS-rebinding protection stays on).
        security = TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "host.docker.internal:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://host.docker.internal:*"],
        )
        mcp.run("streamable-http", host=a.host, port=a.port, transport_security=security)
    else:
        mcp.run()
