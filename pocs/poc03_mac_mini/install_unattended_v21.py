"""Upgrade the protected Mini release tool from the verified V2.0.1 install."""
from contextlib import ExitStack
import fcntl
import getpass
import hashlib
import os
from pathlib import Path
import re
import socket
import sys
import warnings

def checked(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        if entry.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("UNTRUSTED_INSTALL_DESTINATION")
    if not path.is_file():
        raise ValueError("INSTALL_DESTINATION_NOT_FILE")

OLD_DIGESTS = {
    "unattended_release.py": "df3229c72a62ed67ff280c266b9385266230c218e64fc00910b1afd17df73a22",
    "github_release.py": "98c618cf76b82466b1d965b708437cc8133a150fb5e488dc157dac70dbf952c7",
    "shared_release.py": "3e544e6ac05865340f9a81384ac089a718a45b83f779c9cbc30a636685cec07b",
}
PAYLOAD = ("release_api.py", "github_release.py", "shared_release.py", "unattended_release.py")


def install(payload, token):
    from install_unattended_v2 import RULE, SUDOERS, TOOL, atomic
    if os.geteuid() != 0 or socket.gethostname() != "Mac-mini.local":
        raise ValueError("REQUIRE_NATIVE_ADMIN_ON_MAC_MINI")
    os.umask(0o077)
    if not re.fullmatch(rb"github_pat_[A-Za-z0-9_]{20,250}", token):
        raise ValueError("GITHUB_RELEASE_CREDENTIAL_INVALID")
    for name in PAYLOAD:
        compile(payload[name], name, "exec")
    lock = TOOL / "cutover.lock"
    secret = TOOL / "github-release.token"
    for path in (TOOL / "root", TOOL / "ssh", lock, SUDOERS):
        checked(path)

    with lock.open("rb") as handle, ExitStack() as rollback:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if SUDOERS.read_bytes() != RULE or (TOOL / "shared-release.pending").exists():
            raise ValueError("INSTALL_REQUIRES_IDLE_V2_SUDOERS")
        previous = {}
        for name, digest in OLD_DIGESTS.items():
            path = TOOL / name
            checked(path)
            previous[name] = path.read_bytes()
            if hashlib.sha256(previous[name]).hexdigest() != digest:
                raise ValueError("INSTALL_BASELINE_CHANGED")
        for path in (secret, TOOL / "release_api.py"):
            if path.exists() or path.is_symlink():
                raise ValueError("INSTALL_DESTINATION_ALREADY_EXISTS")
        backup = TOOL / "v2.0.1-before-v2.1"
        backup.mkdir(mode=0o700)
        rollback.callback(backup.rmdir)
        for name, data in previous.items():
            rollback.callback((backup / name).unlink, missing_ok=True)
            atomic(backup / name, data, 0o400)
        rollback.callback(secret.unlink, missing_ok=True)
        atomic(secret, token + b"\n", 0o600)
        for name in PAYLOAD:
            path = TOOL / name
            if name in previous:
                rollback.callback(atomic, path, previous[name], 0o444)
            else:
                rollback.callback(path.unlink, missing_ok=True)
            atomic(path, payload[name], 0o444)

        # Check the repo-only permission set against the deployed revision.
        # This runs the reviewed code already installed above, never candidate code.
        sys.path.insert(0, str(TOOL))
        from release_api import GitHub
        from unattended_release import current, verify_github
        client = GitHub(TOOL)
        verify_github(current(), client.fetch)
        rollback.pop_all()
    return client.quota


def rotate(token):
    from install_unattended_v2 import RULE, SUDOERS, TOOL, atomic

    if (os.geteuid() != 0 or socket.gethostname() != "Mac-mini.local"
            or not re.fullmatch(rb"github_pat_[A-Za-z0-9_]{20,250}", token)):
        raise ValueError("GITHUB_RELEASE_ROTATION_REFUSED")
    secret = TOOL / "github-release.token"
    lock = TOOL / "cutover.lock"
    for path in (secret, lock, SUDOERS, *(TOOL / name for name in PAYLOAD)):
        checked(path)
    sys.path.insert(0, str(TOOL))
    from release_api import GitHub, credential
    from unattended_release import current, verify_github

    with lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if SUDOERS.read_bytes() != RULE or (TOOL / "shared-release.pending").exists():
            raise ValueError("ROTATION_REQUIRES_IDLE_RELEASE")
        old = credential(TOOL).encode()
        atomic(secret, token + b"\n", 0o600)
        try:
            client = GitHub(TOOL)
            verify_github(current(), client.fetch)
        except BaseException:
            atomic(secret, old + b"\n", 0o600)
            raise
    return client.quota


def main():
    directory = Path(__file__).resolve().parent
    for name in (*PAYLOAD, Path(__file__).name, "install_unattended_v2.py"):
        checked(directory / name)
    sys.path.insert(0, str(directory))
    if not sys.stdin.isatty():
        raise ValueError("INTERACTIVE_CREDENTIAL_PROVISIONING_REQUIRED")
    if sys.argv[1:] not in ([], ["--rotate"]):
        raise ValueError("INVALID_INSTALL_ARGUMENT")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("WealthPilot GitHub release token (hidden): ").strip().encode()
    if sys.argv[1:]:
        print("WEALTHPILOT_DEPLOY_TOKEN_ROTATED", rotate(token))
    else:
        print("WEALTHPILOT_DEPLOY_V21_INSTALLED",
              install({name: (directory / name).read_bytes() for name in PAYLOAD}, token))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        message = str(exc)
        print(message if re.fullmatch(r"[A-Z0-9_]+", message) else type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
