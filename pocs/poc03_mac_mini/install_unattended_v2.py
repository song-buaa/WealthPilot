"""Install the reviewed V2 payload during one native administrator session.

The caller verifies the reviewed, exact deployment package before invoking this
installer. Runtime releases never invoke this entry or replace these files.
"""

from contextlib import ExitStack
import fcntl
import hashlib
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile

TOOL = Path("/private/etc/wealthpilot/unattended")
SUDOERS = Path("/private/etc/sudoers.d/wealthpilot-unattended")
ORIGINAL = "10a2cafe94db838526a4fd9cc122991afc3c88d5c8082f821a99e32150858cf1"
PAYLOAD = ("unattended_release.py", "shared_release.py", "manual_wealth_bridge.py")
V2_ORIGINAL = {
    "unattended_release.py": "e092b49b9d5b3076761ee8eb4b9a10387072b456a9cf72808a75b3cf318ba092",
    "shared_release.py": "e9a3a12a98df6b775486349277ac525af9669c334c7c4f04527fbc22038b6287",
    "manual_wealth_bridge.py": "dbf665b89c64331c1f2d428313562ccdcfb2bd2e733cb1496afb1c440b1af811",
}
RULE = b"songbin ALL=(root) NOSETENV: NOPASSWD: /private/etc/wealthpilot/unattended/root probe, /private/etc/wealthpilot/unattended/root apply [0-9a-f]*, /private/etc/wealthpilot/unattended/root migrate [0-9a-f]*\n"


def checked(path):
    for entry in (path, *path.parents):
        info = entry.lstat()
        if entry.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("UNTRUSTED_INSTALL_DESTINATION")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("INSTALL_DESTINATION_NOT_FILE")


def atomic(path, data, mode, validate=None):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".wp-tool-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if validate:
            validate(tmp)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def validate_sudoers(path):
    subprocess.run(("/usr/sbin/visudo", "-cf", str(path)), check=True, stdin=subprocess.DEVNULL,
                   capture_output=True, timeout=20, env={"PATH": "/usr/sbin:/usr/bin:/bin"})


def install(payload):
    if os.geteuid() != 0 or socket.gethostname() != "Mac-mini.local":
        raise ValueError("REQUIRE_NATIVE_ADMIN_ON_MAC_MINI")
    os.umask(0o077)
    existing = TOOL / PAYLOAD[0]
    lock = TOOL / "cutover.lock"
    for path in (existing, TOOL / "root", TOOL / "ssh", lock, SUDOERS):
        checked(path)
    with lock.open("rb") as handle, ExitStack() as cleanup:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old_code = existing.read_bytes()
        if (old_code == payload[PAYLOAD[0]] and SUDOERS.read_bytes() == RULE
                and all((TOOL / name).exists() for name in PAYLOAD)):
            for name in PAYLOAD:
                checked(TOOL / name)
                if (TOOL / name).read_bytes() != payload[name]:
                    raise ValueError("INSTALLED_PAYLOAD_MISMATCH")
            return
        old_rule = SUDOERS.read_bytes()
        if (TOOL / "shared-release.pending").exists():
            raise ValueError("INSTALL_REQUIRES_IDLE_RELEASE")
        prior = {PAYLOAD[0]: old_code}
        if old_rule == RULE:
            for name, digest in V2_ORIGINAL.items():
                checked(TOOL / name)
                data = (TOOL / name).read_bytes()
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("INSTALL_BASELINE_CHANGED")
                prior[name] = data
            archive = TOOL / "v2.0-before-v2.0.1"
        else:
            if (hashlib.sha256(old_code).hexdigest() != ORIGINAL
                    or b"unattended/root migrate" in old_rule
                    or any((TOOL / name).exists() or (TOOL / name).is_symlink() for name in PAYLOAD[1:])):
                raise ValueError("INSTALL_BASELINE_CHANGED")
            archive = TOOL / "v1-before-v2"
        archive.mkdir(mode=0o700)
        for name, data in {**prior, "sudoers": old_rule}.items():
            atomic(archive / name, data, 0o400)
        for name in PAYLOAD:
            compile(payload[name], name, "exec")
        for name in (*PAYLOAD[1:], PAYLOAD[0]):
            path = TOOL / name
            if name in prior:
                cleanup.callback(atomic, path, prior[name], 0o444)
            else:
                cleanup.callback(path.unlink, missing_ok=True)
            atomic(path, payload[name], 0o444)
        if old_rule != RULE:
            cleanup.callback(atomic, SUDOERS, old_rule, 0o440, validate_sudoers)
            atomic(SUDOERS, RULE, 0o440, validate_sudoers)
        validate_sudoers("/private/etc/sudoers")
        cleanup.pop_all()


if __name__ == "__main__":
    directory = Path(__file__).resolve().parent
    for name in (*PAYLOAD, Path(__file__).name):
        checked(directory / name)
    install({name: (directory / name).read_bytes() for name in PAYLOAD})
    print("WEALTHPILOT_DEPLOY_V2_INSTALLED")
