from datetime import datetime, timezone
from email.message import EmailMessage
import imaplib
import json
from types import SimpleNamespace

from backend.services.consumption import gmail_sync, icloud_mail


def message(sender="notice@wise.com"):
    mail = EmailMessage()
    mail["From"] = sender
    mail["Subject"] = "Synthetic test"
    mail["Message-ID"] = "<fixture@wise.com>"
    mail.set_content("Example")
    mail.add_alternative("<p>Example</p>", subtype="html")
    mail.add_attachment(b"%PDF-test", maintype="application", subtype="pdf", filename="synthetic.pdf")
    return mail.as_bytes()


class Inbox:
    def __init__(self, messages, *, validity=3, disrupted=None, auth=False):
        self.messages = messages
        self.validity = validity
        self.disrupted = disrupted
        self.auth = auth
        self.calls = []

    def login(self, username, password):
        if self.auth:
            raise imaplib.IMAP4.error("private provider diagnostic")
        return "OK", [b""]

    def select(self, folder, *, readonly):
        assert folder == "INBOX" and readonly
        return "OK", [b""]

    def response(self, name):
        return name, [str(self.validity if name == "UIDVALIDITY" else max(self.messages, default=0) + 1).encode()]

    def uid(self, command, *args):
        self.calls.append((command, args))
        if command == "SEARCH":
            lower = int(args[1].split()[1].split(":")[0])
            return "OK", [" ".join(str(i) for i in self.messages if i >= lower).encode()]
        assert command == "FETCH" and "BODY.PEEK" in args[1]
        uid = int(args[0])
        raw = self.messages[uid]
        if args[1] == "(UID BODY.PEEK[])":
            if self.disrupted == uid:
                raise imaplib.IMAP4.abort("disconnected")
            return "OK", [(f"1 (UID {uid} BODY[]".encode(), raw), b")"]
        return "OK", [(f'1 (UID {uid} RFC822.SIZE {len(raw)} INTERNALDATE "19-Dec-2026 09:01:00 +0000"'.encode(),
                       raw.split(b"\n\n", 1)[0] + b"\n\n"), b")"]

    def logout(self):
        return "BYE", [b""]


def poll(tmp_path, inbox):
    credentials = tmp_path / "credential.json"
    if not credentials.exists():
        credentials.write_text('{"username":"fixture@icloud.com","password":"abcd-efgh-ijkl-mnop"}')
        credentials.chmod(0o600)

    def connector(host, port, *, ssl_context, timeout):
        assert (host, port, timeout) == ("imap.mail.me.com", 993, 10)
        assert ssl_context.check_hostname
        return inbox

    return icloud_mail.poll(tmp_path / "evidence", credentials, connector=connector,
                            now=datetime(2026, 12, 19, tzinfo=timezone.utc))


def test_snapshot_resume_late_uid_and_uidvalidity_rotation(tmp_path):
    raw = message()
    broken = Inbox({1: raw, 2: raw}, disrupted=2)
    assert poll(tmp_path, broken)["reason"] == "IMAP_OR_IO_FAILED"
    assert "SINCE" in broken.calls[0][1][1]
    resumed = Inbox({1: raw, 2: raw, 3: message("spoof@wise.com.example")})
    assert poll(tmp_path, resumed)["archived"] == 1
    assert "SINCE" not in resumed.calls[0][1][1]
    assert not any(a == ("3", "(UID BODY.PEEK[])") for _, a in resumed.calls)
    assert poll(tmp_path, resumed)["archived"] == 0
    reset = poll(tmp_path, Inbox({1: raw}, validity=4))
    assert reset["uidvalidity_reset"] and reset["archived"] == 1
    assert len(list((tmp_path / "evidence/originals").glob("*.eml"))) == 1
    receipts = sorted((tmp_path / "evidence/receipts").glob("*.json"))
    assert len(receipts) == 3 and json.loads(receipts[0].read_text())["attachments"][0]["type"] == "application/pdf"


def test_auth_failure_is_sanitized_and_default_schedule_unchanged(tmp_path):
    denied = Inbox({}, auth=True)
    assert poll(tmp_path, denied)["reason"] == "AUTH_REQUIRED"
    assert "private provider" not in (tmp_path / "evidence/status.json").read_text()
    runtime = object.__new__(gmail_sync.SyncRuntime)
    runtime.cron, runtime.contract, runtime.hsbc_source = True, None, None
    jobs = []
    scheduler = SimpleNamespace(add_job=lambda func, **kwargs: jobs.append(kwargs))
    gmail_sync.register_scheduler(scheduler, runtime)
    assert [job["id"] for job in jobs] == ["daily_consumption_gmail"]
    runtime._native_source = lambda *args: {"enabled": True, "credentials": "/private"}
    gmail_sync.register_scheduler(scheduler, runtime)
    assert jobs[-1]["id"] == "icloud_wise_evidence_poll" and jobs[-1]["minutes"] == 5
