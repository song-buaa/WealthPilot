"""Read original HTML through the existing loopback Web/Tailscale Serve boundary."""
from base64 import b64decode
from contextlib import closing
from datetime import date
import hmac
from ipaddress import ip_address, ip_network
import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from app.shared_sqlite import load_contract
from backend.services.weekly_investment.archive import DEFAULT_QUOTA
from backend.services.weekly_investment.report_config import read_config
from backend.services.weekly_investment.report_workflow import ReportWorkflow

router = APIRouter()


@router.get("/html/{kind}/{cutoff}/{revision}/{fingerprint}")
def download(request: Request, kind: str, cutoff: date, revision: int, fingerprint: str):
    contract = os.environ.get("WEALTHPILOT_SQLITE_CONTRACT")
    if not contract or request.client is None:
        raise HTTPException(status_code=403)
    try:
        peer = ip_address(request.client.host)
    except ValueError:
        raise HTTPException(status_code=403) from None
    # Uvicorn may resolve the trusted loopback proxy's forwarded client IP.
    if not (peer.is_loopback or peer in ip_network("100.64.0.0/10") or peer in ip_network("fd7a:115c:a1e0::/48")):
        raise HTTPException(status_code=403)
    try:
        pid = load_contract(contract)["portfolio_id"]
        config = read_config(Path(contract).parent, pid)
        gate = (config or {}).get("private_html_download")
        identity = request.headers.get("Tailscale-User-Login", "")
        # Serve strips caller-supplied identity headers; the actual Backend and Web
        # proxy listen on trusted loopback only. No Funnel/public Backend route.
        if not gate or not hmac.compare_digest(identity.encode(), gate["owner_login"].encode()):
            raise HTTPException(status_code=403)
        if kind not in {"wealth", "investment"} or not 1 <= revision <= 999999:
            raise HTTPException(status_code=404)
        with closing(ReportWorkflow(config["root"], pid, DEFAULT_QUOTA)) as workflow:
            record = workflow.read(kind, cutoff, revision)
        if record is None or not hmac.compare_digest(record["fingerprint"], fingerprint):
            raise HTTPException(status_code=404)
        artifact = record["document"].get("html_artifact")
        if artifact is None:
            raise HTTPException(status_code=404)
        raw = b64decode(artifact["base64"], validate=True)
        return Response(raw, media_type="text/html", headers={
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'",
            "Content-Disposition": f"inline; filename=\"{artifact['filename']}\"",
        })
    except (ValueError, OSError, RuntimeError, KeyError, TypeError):
        raise HTTPException(status_code=404) from None
