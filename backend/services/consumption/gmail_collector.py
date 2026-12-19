"""Read-only Gmail acquisition and original-file staging for consumption."""

import base64
from collections import Counter
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import unicodedata

from backend.services.consumption.contracts import canonical_json, source_file_hash
from backend.services.consumption.ccb_quality import ccb_facts, reconciliation_errors
from backend.services.consumption.gmail_auth import private_directory, write_private
from backend.services.consumption.import_runner import BootstrapSource, SourceKind, prepare_sources

CMB = SourceKind.CMB_CREDIT
CCB = SourceKind.CCB_CREDIT
WECHAT = SourceKind.WECHAT_WALLET
CMB_SENDER = "ccsvc@message.cmbchina.com"
CCB_SENDER = "service@vip.ccb.com"
QUERIES = {
    CMB: f'from:{CMB_SENDER} subject:"招商银行信用卡电子账单"',
    CCB: f'from:{CCB_SENDER} subject:账单',
}
EXTENSIONS = {CMB: ".pdf", CCB: ".eml", WECHAT: ".xlsx"}
WECHAT_SUBJECT = "微信支付账单流水文件"


class GmailRequestError(RuntimeError):
    def __init__(self, status_code: int):
        self.status_code = status_code


def is_statement(kind, sender: str, subject: str, *, wechat_sender=None) -> bool:
    address = parseaddr(sender)[1].casefold()
    subject = "".join(subject.split())
    if kind == CMB:
        title = unicodedata.normalize("NFKC", subject).casefold()
        return (address == CMB_SENDER and "招商银行信用卡电子账单" in title
                and "招贷" not in title and not title.startswith(("fw:", "fwd:", "转发:")))
    if kind == WECHAT:
        return bool(wechat_sender and address == wechat_sender and WECHAT_SUBJECT in subject)
    return (
        address == CCB_SENDER
        and not subject.casefold().startswith(("fwd:", "fw:", "转发:", "转发："))
        and "账单" in subject and ("信用卡" in subject or "龙卡" in subject)
    )


class Gmail:
    def __init__(self, session, *, wechat_sender=None):
        self.session = session
        self.wechat_sender = wechat_sender

    def get(self, path, **params):
        response = self.session.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages" + path,
            params=params, timeout=40, allow_redirects=False,
        )
        if response.status_code != 200:
            raise GmailRequestError(response.status_code)
        return response.json()

    def message_ids(self, kind):
        seen = set()
        page_tokens = set()
        # Keep the list envelope intact. An empty live search returned a
        # bodyless 204 with a partial-response mask and 200 without it.
        if kind == WECHAT and not self.wechat_sender:
            raise ValueError("WECHAT_SENDER_REQUIRED")
        query = (
            f'from:{self.wechat_sender} subject:"{WECHAT_SUBJECT}" filename:xlsx'
            if kind == WECHAT else QUERIES[kind]
        )
        params = {"q": query, "maxResults": 100}
        while True:
            page = self.get("", **params)
            for item in page.get("messages", []):
                message_id = item["id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
                    raise ValueError("Invalid Gmail message ID")
                if message_id not in seen:
                    seen.add(message_id)
                    yield message_id
            token = page.get("nextPageToken")
            if not token:
                break
            if token in page_tokens:
                raise RuntimeError("Gmail returned a repeated pagination token")
            page_tokens.add(token)
            params["pageToken"] = token

    def statement_payloads(self, kind, message_id):
        path = "/" + message_id
        result = self.get(path, format="metadata", metadataHeaders=["From", "Subject"],
                          fields="payload(headers)")
        headers = {item["name"].lower(): item["value"] for item in result["payload"]["headers"]}
        if not is_statement(kind, headers.get("from", ""), headers.get("subject", ""), wechat_sender=self.wechat_sender):
            return None
        encoded = self.get(path, format="raw", fields="raw")["raw"]
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        message = BytesParser(policy=policy.default).parsebytes(raw)
        if not is_statement(kind, str(message.get("From", "")), str(message.get("Subject", "")), wechat_sender=self.wechat_sender):
            return None
        if kind in {CCB, WECHAT}:
            return [raw]
        pdfs = [
            part.get_payload(decode=True) for part in message.walk()
            if not part.is_multipart()
            and (part.get_content_type() == "application/pdf"
                 or (part.get_filename() or "").lower().endswith(".pdf"))
        ]
        return pdfs or ([raw] if any(part.get_content_type() == "text/html" for part in message.walk()) else [])


def statement_facts(kind, content):
    # Import preparation validates the adapter's normal contract (including
    # SHA-256 and nonempty rows) without constructing an import service.
    parsed = prepare_sources([BootstrapSource(kind, content, "gmail-source")])[0].parsed_statement
    return parsed_statement_facts(kind, parsed)


def parsed_statement_facts(kind, parsed):
    meta = parsed.metadata
    cycle = meta.statement_date or meta.statement_period_end
    identity = None
    if cycle and (meta.account_masked or meta.instrument_masked):
        identity = (kind, meta.account_masked or meta.instrument_masked, cycle)
    if kind == CCB:
        return identity, ccb_facts(parsed), cycle
    if kind == CMB:
        from backend.services.consumption.normalization.rules import classify_source

        rows = []
        for row in parsed.transactions:
            facts = row.to_dict()
            evidence = classify_source(
                raw_description=row.raw_description, account_type="CREDIT_CARD", source_amount=row.amount,
                source_section=row.parser_provenance.get("statement_section"),
            )
            rows.append((
                facts["transaction_date"] or "", facts["posting_date"] or "",
                row.instrument_masked or "", facts["amount"], row.currency,
                facts["settlement_amount"] or "", row.settlement_currency or "",
                "".join(unicodedata.normalize("NFKC", row.raw_description).casefold().split()),
                evidence.event_type.value,
            ))
        return identity, tuple(sorted(rows)), cycle
    # Ignore container/header and row positions. Retain multiset cardinality,
    # signed amounts, and the rest of the normalized source facts.
    rows = []
    for row in parsed.transactions:
        facts = row.to_dict()
        for field in ("source_row_index", "source_row_identity", "parser_provenance"):
            facts.pop(field, None)
        if section := row.parser_provenance.get("statement_section"):
            facts["statement_section"] = section
        rows.append(canonical_json(facts))
    return identity, tuple(sorted(rows)), cycle


def ccb_mime_payloads(raw):
    """Route a bank-direct MIME envelope; MIME type is only a hint."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if not is_statement(CCB, str(message.get("From", "")), str(message.get("Subject", ""))):
        return ()
    pdfs = []
    for part in message.iter_attachments():
        value = part.get_payload(decode=True)
        if value and value.startswith(b"%PDF-"):
            pdfs.append((value, ".pdf"))
        elif part.get_content_type() == "application/pdf" or (part.get_filename() or "").lower().endswith(".pdf"):
            return ()
    return tuple(pdfs) or ((raw, ".eml"),)


def wechat_mime_payloads(raw, sender):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if not is_statement(WECHAT, str(message.get("From", "")), str(message.get("Subject", "")), wechat_sender=sender):
        return ()
    # Use Gmail's first authentication result and require an aligned sending domain.
    auth = str(message.get("Authentication-Results", "")).lower()
    domain = re.escape(sender.rsplit("@", 1)[1])
    if not (auth.startswith("mx.google.com;") and re.search(r"\bdmarc=pass\b", auth)
            and re.search(rf"\bheader\.from={domain}(?:\s|;|$)", auth)):
        return ()
    return tuple((payload, ".xlsx") for part in message.iter_attachments()
                 if (part.get_filename() or "").casefold().endswith(".xlsx")
                 and (payload := part.get_payload(decode=True)))


def archive_artifacts(directory, kind):
    suffixes = (".eml", ".pdf") if kind in {CMB, CCB} else (EXTENSIONS[kind],)
    return [path for suffix in suffixes for path in directory.glob("*" + suffix)]


def collect(gmail: Gmail, state: Path, kinds, manual_files=(), *, incremental=False):
    """Archive untouched bytes with separate duplicate and review staging."""
    # A single collector indexes/stages originals at a time, even if invoked
    # concurrently. The protected directory also contains the lock file.
    fd = os.open(state / "archive.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _collect_locked(gmail, state, kinds, manual_files, incremental)


def _collect_locked(gmail, state, kinds, manual_files, incremental):
    logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
    reports = {}
    for kind in kinds:
        extension = EXTENSIONS[kind]
        root = private_directory(state / kind.value)
        originals = private_directory(root / "originals")
        duplicates = private_directory(root / "duplicates")
        review = private_directory(root / "review")
        messages = private_directory(root / "source-messages")
        index = {}
        manual_hashes = set()
        hashes = {p.stem for directory in (originals, duplicates, review) for p in archive_artifacts(directory, kind)}

        def index_source(identity, rows):
            if identity:
                index.setdefault(identity, set()).add(rows)

        for path in (*archive_artifacts(originals, kind), *archive_artifacts(review, kind)):
            if kind == WECHAT:
                continue
            try:
                identity, rows, _ = statement_facts(kind, path.read_bytes())
                index_source(identity, rows)
            except Exception:
                if path.parent == originals:
                    raise RuntimeError("Existing original failed adapter validation") from None
        for manual_kind, path in manual_files:
            if manual_kind == kind:
                content = path.read_bytes()
                identity, rows, _ = statement_facts(kind, content)
                index_source(identity, rows)
                manual_hashes.add(source_file_hash(content))

        stats = Counter(messages=0, accepted_messages=0, acquired=0, parsed=0, parse_failed=0,
                        missing_payload=0, new=0, exact_duplicate=0, manual_exact_duplicate=0, same_statement=0,
                        cycle_conflict=0, identity_unavailable=0, query_matches=0, already_discovered=0)
        months = Counter()
        latest = None
        seen_path = root / "gmail-discovery.json"
        discovered = set(json.loads(seen_path.read_bytes())) if incremental and seen_path.exists() else set()
        for message_id in gmail.message_ids(kind):
            stats["query_matches"] += 1
            if incremental and source_file_hash(message_id.encode()) in discovered:
                stats["already_discovered"] += 1
                continue
            stats["messages"] += 1
            payloads = gmail.statement_payloads(kind, message_id)
            if payloads is None:
                continue
            stats["accepted_messages"] += 1
            artifacts = []
            receipt = None
            errors_before = stats["missing_payload"] + stats["parse_failed"]
            if kind in {CCB, WECHAT}:
                for raw in payloads:
                    if re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
                        write_private(messages / (message_id + ".eml"), raw)
                        receipt = {"message_id": message_id, "mime_sha256": source_file_hash(raw), "statements": []}
                    if kind == CCB:
                        artifacts.extend(ccb_mime_payloads(raw))
                    else:
                        artifacts.extend(wechat_mime_payloads(raw, gmail.wechat_sender))
            else:
                for body in payloads:
                    if not body:
                        stats["missing_payload"] += 1
                    elif body.startswith(b"%PDF-"):
                        artifacts.append((body, extension))
                    elif b"content-type:" in body[:4096].lower():
                        if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
                            raise ValueError("Invalid Gmail message ID")
                        write_private(messages / (message_id + ".eml"), body)
                        receipt = {"message_id": message_id, "mime_sha256": source_file_hash(body), "statements": []}
                        artifacts.append((body, ".eml"))
            if not artifacts and stats["missing_payload"] + stats["parse_failed"] == errors_before:
                stats["missing_payload"] += 1
            for content, suffix in artifacts:
                if not content:
                    stats["missing_payload"] += 1
                    continue
                stats["acquired"] += 1
                digest = source_file_hash(content)
                try:
                    if kind in {CCB, WECHAT} or (kind == CMB and suffix == ".eml"):
                        prepared, = prepare_sources((BootstrapSource(kind, content, "gmail-source"),))
                        parsed = prepared.parsed_statement
                        identity, rows, cycle = parsed_statement_facts(kind, parsed)
                        errors = reconciliation_errors(parsed) if kind == CCB else ()
                        if kind == CMB:
                            from backend.services.consumption.adapters.cmb_credit_card_eml import cmb_eml_errors

                            errors = cmb_eml_errors(parsed)
                    else:
                        identity, rows, cycle = statement_facts(kind, content)
                        errors = ()
                except Exception:
                    stats["parse_failed"] += 1
                    if receipt is not None and kind == WECHAT:
                        receipt["statements"].append({"source_sha256": digest, "quality_reasons": ["ADAPTER_VALIDATION_FAILED"]})
                    if digest not in hashes:
                        write_private(review / (digest + suffix), content)
                        hashes.add(digest)
                    continue
                stats["parsed"] += 1
                if receipt is not None:
                    receipt["statements"].append({
                        "source_sha256": digest, "source_format": suffix[1:].upper(),
                        "statement_date": cycle.isoformat() if cycle else None,
                        "statement_identity": list(identity[:2]) + [cycle.isoformat()] if identity else None,
                        "quality_reasons": list(errors),
                    })
                    if kind == WECHAT:
                        receipt["statements"][-1].update({
                            "start": parsed.metadata.statement_period_start.isoformat(),
                            "end": parsed.metadata.statement_period_end.isoformat(),
                        })
                if cycle:
                    months[cycle.strftime("%Y-%m")] += 1
                    latest = max(latest or cycle, cycle)
                if digest in hashes:
                    stats["exact_duplicate"] += 1
                    continue
                if digest in manual_hashes:
                    destination, status = duplicates, "manual_exact_duplicate"
                elif not identity:
                    destination, status = review, "identity_unavailable"
                elif kind != WECHAT and rows in index.get(identity, ()):
                    destination, status = duplicates, "same_statement"
                elif kind != WECHAT and identity in index:
                    destination, status = review, "cycle_conflict"
                elif errors:
                    destination, status = review, "quality_review"
                else:
                    destination, status = originals, "new"
                write_private(destination / (digest + suffix), content)
                hashes.add(digest)
                index_source(identity, rows)
                stats[status] += 1
            if receipt is not None:
                write_private(messages / (message_id + ".json"), canonical_json(receipt).encode())
            if incremental and artifacts and errors_before == stats["missing_payload"] + stats["parse_failed"]:
                discovered.add(source_file_hash(message_id.encode()))
                write_private(seen_path, json.dumps(sorted(discovered)).encode())
        reports[kind.value] = {**stats, "statement_months": dict(sorted(months.items())), "latest_statement_date": latest.isoformat() if latest else None}
    return reports
