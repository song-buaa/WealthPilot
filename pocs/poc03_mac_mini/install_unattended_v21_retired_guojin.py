"""Install only the reviewed Guojin preflight repair via native Mini administration."""
import fcntl
import hashlib
import importlib.util
import os
from pathlib import Path
import socket
import sys

BASELINE = "4f449c86346ec1a685cfb0d17d169c8f02c8660a6b7f1a9085617932ab9dafc5"
PAYLOAD = "unattended_release.py"


def load_module(path):
    spec = importlib.util.spec_from_file_location("_wealthpilot_reviewed_deploy_repair", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install(directory):
    if os.geteuid() != 0 or socket.gethostname() != "Mac-mini.local":
        raise ValueError("REQUIRE_NATIVE_ADMIN_ON_MAC_MINI")
    os.umask(0o077)

    # The package is installed in a fixed root-owned location. Check the
    # entire path before importing the previously reviewed installer helper.
    for path in (directory, *directory.parents):
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("UNTRUSTED_INSTALL_SOURCE")
    helper = directory / "install_unattended_v2.py"
    info = helper.lstat()
    if helper.is_symlink() or not helper.is_file() or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("UNTRUSTED_INSTALL_SOURCE")
    existing = load_module(helper)
    tool = existing.TOOL
    deployed = tool / PAYLOAD
    lock = tool / "cutover.lock"
    for path in (directory / PAYLOAD, deployed, lock, tool / "root", tool / "ssh", existing.SUDOERS):
        existing.checked(path)
    replacement = (directory / PAYLOAD).read_bytes()
    compile(replacement, PAYLOAD, "exec")

    with lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (tool / "shared-release.pending").exists() or existing.SUDOERS.read_bytes() != existing.RULE:
            raise ValueError("INSTALL_REQUIRES_IDLE_V21")
        previous = deployed.read_bytes()
        if previous == replacement:
            load_module(deployed).ensure_idle()
            return "ALREADY_INSTALLED"
        if hashlib.sha256(previous).hexdigest() != BASELINE:
            raise ValueError("INSTALL_BASELINE_CHANGED")
        # Execute only the exact reviewed, root-owned payload and only its
        # read-only idle check. No candidate code or launchd writes are needed.
        load_module(directory / PAYLOAD).ensure_idle()
        backup = tool / "v2.1-before-retired-guojin"
        backup.mkdir(mode=0o700)
        existing.atomic(backup / PAYLOAD, previous, 0o400)
        try:
            existing.atomic(deployed, replacement, 0o444)
            if deployed.read_bytes() != replacement:
                raise ValueError("INSTALL_READBACK_MISMATCH")
            load_module(deployed).ensure_idle()
        except BaseException:
            existing.atomic(deployed, previous, 0o444)
            raise
        return "INSTALLED"


if __name__ == "__main__":
    if sys.argv[1:]:
        raise SystemExit("INVALID_INSTALL_ARGUMENT")
    print("WEALTHPILOT_RETIRED_GUOJIN_GATE", install(Path(__file__).absolute().parent))
