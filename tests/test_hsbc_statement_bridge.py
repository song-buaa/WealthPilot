"""Bounded original-byte transport with a synthetic file and statement Owner."""
import hashlib
from contextlib import nullcontext
from email.message import Message
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import database
from backend.services import portfolio_history
from backend.api import hsbc_statement, wealth
from pocs.chatgpt_skills.hsbc_statement import ChatGPTFile


HOST = "files.oaiusercontent.com"
URL = f"https://{HOST}/synthetic.pdf?signature=fixture"
PREFIX = "/api/wealth/hsbc-statement"


def synthetic_pdf():
    """Generate a valid one-page PDF with an empty page and no private data."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, data in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode() + data + b"\nendobj\n")
    xref = len(out)
    out.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


def response(data, content_type="application/pdf"):
    result = BytesIO(data)
    result.status = 200
    result.headers = Message()
    result.headers["Content-Type"] = content_type
    return result


def test_original_bytes_reach_statement_owner_after_private_auth(tmp_path, monkeypatch):
    from backend.core import demo_mode

    pdf = synthetic_pdf()
    token = tmp_path / "token"
    token.write_text("t" * 40)
    token.chmod(0o600)
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setattr(wealth, "_pid", lambda: 7)
    monkeypatch.setenv("WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE", str(token))
    monkeypatch.delenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", HOST)
    monkeypatch.setattr(database, "get_session", lambda: nullcontext("fixture-session"))
    reads, commits = [], []

    def open_file(request, *, timeout):
        reads.append(request.full_url)
        assert timeout == hsbc_statement.DOWNLOAD_TIMEOUT
        return response(pdf)

    def preview(session, portfolio_id, received):
        assert session == "fixture-session" and portfolio_id == 7 and received == pdf
        return {"sha256": hashlib.sha256(received).hexdigest(), "preview_token": "fixture"}

    def commit(session, portfolio_id, token, fingerprint, confirmation):
        assert session == "fixture-session" and portfolio_id == 7
        commits.append((token, fingerprint, confirmation))
        return {"status": "fixture"}

    monkeypatch.setattr(hsbc_statement, "build_opener", lambda *a: SimpleNamespace(open=open_file))
    monkeypatch.setattr(portfolio_history, "hsbc_statement_update",
                        SimpleNamespace(preview_statement=preview, commit_statement=commit), raising=False)
    app = FastAPI()
    app.include_router(wealth.router, prefix="/api/wealth")
    client = TestClient(app)
    args = {"file": {"file_id": "synthetic", "download_url": URL}}
    headers = {"Authorization": "Bearer " + "t" * 40, "X-WealthPilot-Portfolio": "7"}
    assert client.post(PREFIX + "/preview", json=args).status_code == 403
    assert client.post(PREFIX + "/preview", json=args,
                       headers={**headers, "X-WealthPilot-Portfolio": "8"}).status_code == 403
    assert reads == []
    receipt = client.post(PREFIX + "/preview", json=args, headers=headers)
    assert receipt.json()["sha256"] == hashlib.sha256(pdf).hexdigest()
    assert reads == [URL] and commits == []
    confirm = {"preview_token": "fixture", "fingerprint": "abc", "confirmation": "原文确认"}
    assert client.post(PREFIX + "/commit", json=confirm, headers=headers).json() == {"status": "fixture"}
    assert commits == [("fixture", "abc", "原文确认")] and reads == [URL]


@pytest.mark.parametrize("url", [
    "http://files.oaiusercontent.com/synthetic.pdf",
    "https://files.oaiusercontent.com.evil.invalid/synthetic.pdf",
    "https://files.oaiusercontent.com@evil.invalid/synthetic.pdf",
    "https://files.oaiusercontent.com:443/synthetic.pdf",
    "https://files.oaiusercontent.com/synthetic.pdf#other",
])
def test_download_rejects_unpinned_url_before_open(monkeypatch, url):
    def forbidden(*args):
        pytest.fail("must reject URL before opening")

    monkeypatch.setattr(hsbc_statement, "build_opener", forbidden)
    with pytest.raises(HTTPException, match="HSBC_STATEMENT_INVALID_ATTACHMENT_URL"):
        hsbc_statement._read_pdf(ChatGPTFile(file_id="fixture", download_url=url), HOST)


def test_download_enforces_byte_limit_even_without_content_length(monkeypatch):
    monkeypatch.setattr(hsbc_statement, "MAX_PDF_BYTES", 16)
    monkeypatch.setattr(hsbc_statement, "build_opener",
                        lambda *a: SimpleNamespace(open=lambda *x, **k: response(synthetic_pdf())))
    with pytest.raises(HTTPException, match="HSBC_STATEMENT_FILE_TOO_LARGE"):
        hsbc_statement._read_pdf(ChatGPTFile(file_id="fixture", download_url=URL), HOST)


def test_authenticated_observation_returns_only_host_without_download_or_commit(tmp_path, monkeypatch):
    from backend.core import demo_mode

    def forbidden(*args, **kwargs):
        pytest.fail("observation must not download or open a database session")

    token = tmp_path / "token"
    token.write_text("t" * 40)
    token.chmod(0o600)
    monkeypatch.setattr(demo_mode, "PUBLIC_DEMO_MODE", False)
    monkeypatch.setattr(wealth, "_pid", lambda: 7)
    monkeypatch.setenv("WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE", str(token))
    monkeypatch.delenv("WEALTHPILOT_ANALYSIS_PREPARE_TOKEN_FILE", raising=False)
    monkeypatch.setenv("WEALTHPILOT_HSBC_CHATGPT_HOST_OBSERVE", "1")
    monkeypatch.delenv("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", raising=False)
    monkeypatch.setattr(hsbc_statement, "_read_pdf", forbidden)
    monkeypatch.setattr(database, "get_session", forbidden)
    app = FastAPI()
    app.include_router(wealth.router, prefix="/api/wealth")
    client = TestClient(app)
    headers = {"Authorization": "Bearer " + "t" * 40, "X-WealthPilot-Portfolio": "7"}
    args = {"file": {"file_id": "synthetic", "download_url": URL}}
    assert client.post(PREFIX + "/preview", json=args).status_code == 403
    assert client.post(PREFIX + "/preview", json=args,
                       headers={**headers, "X-WealthPilot-Portfolio": "8"}).status_code == 403

    observed = client.post(PREFIX + "/preview", json=args, headers=headers)
    assert observed.json() == {"status": "HOST_OBSERVED", "host": HOST}
    # Observation continues to suppress download if an operator has pre-pinned a host.
    monkeypatch.setenv("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", HOST)
    assert client.post(PREFIX + "/preview", json=args, headers=headers).json() == observed.json()
    confirm = {"preview_token": "fixture", "fingerprint": "abc", "confirmation": "原文确认"}
    assert client.post(PREFIX + "/commit", json=confirm, headers=headers).status_code == 503

    wrong = client.post(PREFIX + "/preview", headers=headers, json={"file": {
        "file_id": "synthetic", "download_url": "https://files.oaiusercontent.com.untrusted.invalid/test?private=x"}})
    assert wrong.status_code == 422 and "private=x" not in wrong.text
    missing = client.post(PREFIX + "/preview", headers=headers, json={"file": {"download_url": URL}})
    assert missing.json() == {"detail": "HSBC_STATEMENT_INVALID_INPUT"}
    assert URL not in missing.text


def test_alternate_official_host_distinct_from_malformed_url(monkeypatch):
    def forbidden(*args):
        pytest.fail("must reject unpinned host before opening")

    monkeypatch.setattr(hsbc_statement, "build_opener", forbidden)
    file = ChatGPTFile(file_id="fixture", download_url="https://another.oaiusercontent.com/file?no-log=yes")
    with pytest.raises(HTTPException, match="HSBC_STATEMENT_ATTACHMENT_HOST_MISMATCH") as exc:
        hsbc_statement._read_pdf(file, HOST)
    assert "no-log" not in str(exc.value)


@pytest.mark.parametrize("mime,content_type,contents,error", [
    ("image/png", "application/pdf", b"%PDF-fixture", "ATTACHMENT_MIME_UNSUPPORTED"),
    ("application/pdf", "text/html", b"%PDF-fixture", "RESPONSE_MIME_UNSUPPORTED"),
    ("application/pdf", "application/octet-stream", b"not-pdf", "PDF_SIGNATURE_MISMATCH"),
])
def test_only_expected_pdf_media_and_magic(monkeypatch, mime, content_type, contents, error):
    monkeypatch.setattr(hsbc_statement, "build_opener",
                        lambda *a: SimpleNamespace(open=lambda *x, **k: response(contents, content_type)))
    with pytest.raises(HTTPException, match="HSBC_STATEMENT_" + error):
        hsbc_statement._read_pdf(ChatGPTFile(file_id="fixture", download_url=URL, mime_type=mime), HOST)


def test_new_official_host_report_does_not_fetch_or_leak_signed_inputs(monkeypatch):
    monkeypatch.setenv("WEALTHPILOT_HSBC_CHATGPT_FILE_HOST", HOST)
    monkeypatch.delenv("WEALTHPILOT_HSBC_CHATGPT_HOST_OBSERVE", raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("untrusted official hostname must not be fetched or parsed")

    monkeypatch.setattr(hsbc_statement, "_read_pdf", forbidden)
    monkeypatch.setattr(database, "get_session", forbidden)
    file = ChatGPTFile(file_id="fixture-private", mime_type="application/pdf",
                       download_url="https://another.oaiusercontent.com/private.pdf?secret=masked")
    from pocs.chatgpt_skills.hsbc_statement import PreviewStatement

    out = hsbc_statement._statement("preview", PreviewStatement(file=file), 7)
    assert out == {"status": "ATTACHMENT_HOST_NOT_PINNED", "host": "another.oaiusercontent.com"}
