import base64
from datetime import date
from email.message import EmailMessage
from types import SimpleNamespace

from backend.services.consumption import gmail_collector as collector


def test_gmail_list_paginates_and_only_fetches_raw_for_matching_headers(monkeypatch):
    gmail = collector.Gmail(None)
    calls = []
    message = EmailMessage()
    message["From"] = collector.CMB_SENDER
    message["Subject"] = "招商银行信用卡电子账单"
    message.set_content("synthetic")
    pdf = b"%PDF-synthetic"
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="statement.pdf")
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")

    def get(path, **params):
        calls.append((path, params))
        if not path:
            assert "fields" not in params
            if "pageToken" not in params:
                return {"messages": [{"id": "a"}], "nextPageToken": "next"}
            return {"messages": [{"id": "a"}, {"id": "b"}]}
        if params["format"] == "raw":
            return {"raw": encoded}
        sender = collector.CMB_SENDER if path == "/a" else "other@example.org"
        return {"payload": {"headers": [
            {"name": "From", "value": sender}, {"name": "Subject", "value": str(message["Subject"])},
        ]}}

    monkeypatch.setattr(gmail, "get", get)
    assert list(gmail.message_ids(collector.CMB)) == ["a", "b"]
    assert gmail.statement_payloads(collector.CMB, "a") == [pdf]
    assert gmail.statement_payloads(collector.CMB, "b") is None
    assert not any(path == "/b" and params.get("format") == "raw" for path, params in calls)


def test_empty_ccb_query_makes_no_message_requests(monkeypatch):
    gmail = collector.Gmail(None)

    def get(path, **params):
        assert path == ""
        assert params["q"] == collector.QUERIES[collector.CCB]
        assert "fields" not in params
        return {"resultSizeEstimate": 0}

    monkeypatch.setattr(gmail, "get", get)
    assert list(gmail.message_ids(collector.CCB)) == []


def test_ccb_scope():
    assert collector.is_statement(collector.CCB, collector.CCB_SENDER, "龙卡信用卡账单")
    assert not collector.is_statement(collector.CCB, collector.CCB_SENDER + ".example.org", "龙卡信用卡账单")
    assert not collector.is_statement(collector.CCB, collector.CCB_SENDER, "龙卡活动")


def test_ccb_returns_original_mime_bytes(monkeypatch):
    message = EmailMessage()
    message["From"] = collector.CCB_SENDER
    message["Subject"] = "建行龙卡信用卡账单"
    message.set_content("<table></table>", subtype="html")
    raw = message.as_bytes()
    gmail = collector.Gmail(None)

    def get(path, **params):
        if params["format"] == "raw":
            return {"raw": base64.urlsafe_b64encode(raw).decode().rstrip("=")}
        return {"payload": {"headers": [
            {"name": "From", "value": collector.CCB_SENDER},
            {"name": "Subject", "value": str(message["Subject"])},
        ]}}

    monkeypatch.setattr(gmail, "get", get)
    assert gmail.statement_payloads(collector.CCB, "ccb") == [raw]


def test_incremental_collection_skips_only_successfully_archived_messages(tmp_path, monkeypatch):
    calls = []
    cycle = date(2026, 11, 12)
    monkeypatch.setattr(collector, "statement_facts", lambda kind, content: (
        (kind, "synthetic", cycle), ("row",), cycle,
    ))

    def get(_kind, msg):
        calls.append(msg)
        return [b"%PDF-synthetic"] if msg == "accepted" else [b"broken"]

    gmail = SimpleNamespace(message_ids=lambda _: ["accepted", "retry-me"], statement_payloads=get)
    collector.collect(gmail, tmp_path, [collector.CMB], incremental=True)
    again = collector.collect(gmail, tmp_path, [collector.CMB], incremental=True)[collector.CMB]
    assert calls == ["accepted", "retry-me", "retry-me"]
    assert again["messages"] == 1 and again["missing_payload"] == 1


def test_archive_deduplicates_resends_and_holds_changed_or_uncertain_cycles(tmp_path, monkeypatch):
    cycle = date(2026, 8, 12)
    identity = (collector.CMB, "test", cycle)
    pdfs = [b"%PDF-a", b"%PDF-reissue", b"%PDF-changed", b"%PDF-unknown", b"%PDF-a"]
    facts = {
        pdfs[0]: (identity, ("row", "row"), cycle),
        pdfs[1]: (identity, ("row", "row"), cycle),
        pdfs[2]: (identity, ("row",), cycle),
        pdfs[3]: (None, ("row",), None),
    }
    monkeypatch.setattr(collector, "statement_facts", lambda kind, content: facts[content])
    gmail = SimpleNamespace(
        message_ids=lambda kind: ["first"],
        statement_payloads=lambda kind, mid: pdfs,
    )
    report = collector.collect(gmail, tmp_path, [collector.CMB])[collector.CMB]
    assert [report[key] for key in (
        "new", "same_statement", "cycle_conflict", "identity_unavailable", "exact_duplicate",
    )] == [1, 1, 1, 1, 1]
    assert report["statement_months"] == {"2026-08": 4}
    assert len(list(tmp_path.rglob("*.pdf"))) == 4
    second = collector.collect(gmail, tmp_path, [collector.CMB])[collector.CMB]
    assert second["exact_duplicate"] == 5
    assert len(list(tmp_path.rglob("*.pdf"))) == 4
