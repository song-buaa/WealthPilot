"""Configure the optional manual-wealth bridge as the service UID."""
import ast
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import sys
import tempfile

ROOT = Path("/Users/songbin/Library/Application Support/WealthPilotProd")
ANCHOR = "prepare_config=a.prepare_config,"
KEY = "WEALTHPILOT_MANUAL_WEALTH_TOKEN_FILE"


def private_bytes(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("PRIVATE_LAUNCHER_REQUIRED")
    return path.read_bytes()


def atomic(path, data):
    fd, name = tempfile.mkstemp(prefix=".manual-wealth.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def rollback(root, diagnostic):
    runtime = root / "full-app/runtime-env.json"
    # The release entry only calls this with writers stopped and the launch
    # pins restored from the pre-cutover backup.
    original = diagnostic / (runtime.name + ".before")
    if original.exists():
        atomic(runtime, private_bytes(original))
    for name in ("manual-wealth-bridge.json", "manual-wealth-bridge.token"):
        path = root / "config" / name
        if path.exists():
            private_bytes(path)
            path.unlink()


def bridge_inputs(root):
    runtime = root / "full-app/runtime-env.json"
    launcher = root / "skills-iteration1/Run_Skills_Endpoint.py"
    config = root / "config/manual-wealth-bridge.json"
    token = root / "config/manual-wealth-bridge.token"
    paths = (token, config, runtime, launcher)
    if any(path.parent.resolve() != path.parent for path in paths) or any(path.exists() or path.is_symlink() for path in (token, config)):
        raise ValueError("UNEXPECTED_BRIDGE_PATH")
    runtime_original = private_bytes(runtime)
    launcher_original = private_bytes(launcher)
    env = json.loads(runtime_original)
    text = launcher_original.decode()
    if KEY in env or "manual_wealth_config=" in text or text.count(ANCHOR) != 1:
        raise ValueError("UNEXPECTED_BRIDGE_BASELINE")
    patched = text.replace(ANCHOR, ANCHOR + f"manual_wealth_config={str(config)!r},")
    ast.parse(patched)
    return runtime, launcher, config, token, runtime_original, launcher_original, env, patched


def install(root, diagnostic):
    runtime, launcher, config, token, runtime_original, launcher_original, env, text = bridge_inputs(root)
    env[KEY] = str(token)
    originals = {runtime: runtime_original, launcher: launcher_original}
    for path, original in originals.items():
        with open(diagnostic / (path.name + ".before"), "xb", opener=private_create) as saved:
            saved.write(original)
    changes = {
        token: (secrets.token_urlsafe(48) + "\n").encode(),
        config: json.dumps({"base_url": "http://127.0.0.1:8790", "token_file": str(token)}).encode(),
        runtime: (json.dumps(env, ensure_ascii=False, indent=2) + "\n").encode(),
        launcher: text.encode(),
    }
    written = []
    try:
        for path, content in changes.items():
            atomic(path, content)
            written.append(path)
            if private_bytes(path) != content:
                raise ValueError("BRIDGE_READBACK_MISMATCH")
    except BaseException:
        for path in reversed(written):
            if path in originals:
                atomic(path, originals[path])
            else:
                path.unlink()
        raise


def private_create(path, flags):
    return os.open(path, flags, 0o600)


if __name__ == "__main__":
    if socket.gethostname() != "Mac-mini.local" or os.getuid() != 501 or len(sys.argv) != 3 or sys.argv[1] not in {"install", "rollback", "preflight"}:
        sys.exit("REQUIRE_MAC_MINI_SERVICE_USER")
    diagnostic = Path(sys.argv[2]).resolve()
    if sys.argv[1] == "preflight":
        try:
            bridge_inputs(ROOT)
        except (OSError, ValueError, SyntaxError):
            sys.exit("MANUAL_WEALTH_BRIDGE_PREFLIGHT_FAILED")
        sys.exit(0)
    info = diagnostic.stat()
    if diagnostic.parent != ROOT / "diagnostics" or info.st_uid != 501 or stat.S_IMODE(info.st_mode) != 0o700:
        sys.exit("REQUIRE_PRIVATE_DIAGNOSTIC_DIRECTORY")
    try:
        (install if sys.argv[1] == "install" else rollback)(ROOT, diagnostic)
    except Exception:
        sys.exit("MANUAL_WEALTH_BRIDGE_CONFIGURATION_FAILED")
    print("MANUAL_WEALTH_BRIDGE_CONFIGURATION_VERIFIED")
