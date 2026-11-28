"""Desktop OAuth and private local state for the statement collector."""

import json
import logging
import os
from pathlib import Path
import stat
import tempfile

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"


def private_directory(path: Path) -> Path:
    path = path.resolve()
    forbidden = {"Documents", "Desktop", "Mobile Documents", "CloudStorage"}
    if forbidden.intersection(path.parts) or any(
        (parent / ".git").exists() for parent in (path, *path.parents)
    ):
        raise ValueError("Collector state must live outside Git and synced directories")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Collector directory must be owned by this user with mode 0700")
    return path


def write_private(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def authorize(client_file: Path, state: Path) -> None:
    client = json.loads(client_file.read_bytes())["installed"]
    # Accept only Google's own endpoints. The downloaded config supplies the
    # client binding, not arbitrary redirect or token destinations.
    config = {"installed": {
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "auth_uri": AUTH_URI,
        "token_uri": TOKEN_URI,
    }}
    flow = InstalledAppFlow.from_client_config(
        config, scopes=[SCOPE], autogenerate_code_verifier=True,
    )
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)
    credentials = flow.run_local_server(
        host="127.0.0.1", port=0, timeout_seconds=300,
        authorization_prompt_message=None, prompt="consent",
    )
    if not credentials.refresh_token or set(credentials.granted_scopes or ()) != {SCOPE}:
        raise ValueError("Expected an offline grant with exactly Gmail readonly")
    write_private(state / "oauth.json", credentials.to_json().encode())


def refresh(state: Path) -> Credentials:
    path = state / "oauth.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("OAuth state requires an owner-only regular file")
    saved = json.loads(path.read_bytes())
    if set(saved["scopes"]) != {SCOPE}:
        raise ValueError("Unexpected OAuth scope")
    credentials = Credentials.from_authorized_user_info(saved, scopes=[SCOPE])
    # Refresh on every invocation so standalone runs verify the offline grant.
    credentials.refresh(Request())
    if set(credentials.granted_scopes or [SCOPE]) != {SCOPE}:
        raise ValueError("Unexpected refreshed OAuth scope")
    write_private(path, credentials.to_json().encode())
    return credentials
