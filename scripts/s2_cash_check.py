"""Owner-only Mini console. Attest a dormant role via GET, never activate it."""
import getpass
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import warnings

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def private_dir(folder):
    st = folder.stat()
    if (folder.resolve(strict=True) != folder or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700):
        raise ValueError("S2_CASH_UNSAFE_DIRECTORY")


def _create_once(path, data):
    from app.shared_sqlite import private_file
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        private_file(tmp, 0o600)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _public(folder):
    from app.shared_sqlite import private_file
    pending = folder / "s8-cash.pending"
    if not pending.exists() and not pending.is_symlink():
        key = Ed25519PrivateKey.generate()
        _create_once(pending, key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    result = serialization.load_pem_private_key(private_file(pending, 0o600).read_bytes(), password=None)
    if not isinstance(result, Ed25519PrivateKey):
        raise ValueError("S2_CASH_NOT_ED25519")
    return result


def install(folder, runtime, *, existing=True):
    from app.shared_sqlite import private_file
    from backend.services.action.s2_cash_scope import FILE, verify_role
    from backend.services.action.brokers.binance_spot_execution import quant_configuration
    from backend.services.broker_sync.binance.client import configuration
    private_dir(folder)
    private_dir(runtime.parent)
    cfg = json.loads(private_file(runtime, 0o600).read_bytes())
    if Path(cfg["WEALTHPILOT_SQLITE_CONTRACT"]).parent != folder:
        raise ValueError("S2_CASH_WRONG_CONTRACT")
    path = folder / FILE
    if path.exists() or path.is_symlink():
        raise FileExistsError
    # One isolated process, not the business service. Ignore inherited role overrides.
    for name in list(os.environ):
        if name.startswith("BINANCE_"):
            del os.environ[name]
    for name in ("BINANCE_UID", "BINANCE_HTTPS_CONNECT_PORT", "BINANCE_API_KEY",
                 "BINANCE_API_SECRET", "WEALTHPILOT_SQLITE_CONTRACT"):
        os.environ[name] = cfg[name]
    reader, quant = configuration(), quant_configuration()
    signer = None
    if not existing:
        signer = _public(folder)
        print("仅将以下公钥粘贴到本人币安 API 管理页，保存权限后继续。")
        print(signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii"))
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        key = getpass.getpass("独立划转 API Key（不回显）: ")
        secret = getpass.getpass("对应 Secret（不回显）: ") if existing else None
    verify_role(key, secret, reader=reader, quant=quant, signer=signer)
    if existing:
        blob = dict(BINANCE_S8_CASH_KEY=key, BINANCE_S8_CASH_SECRET=secret)
    else:
        private = signer.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        blob = dict(BINANCE_S8_CASH_KEY=key, private_key=private.decode("ascii"))
    _create_once(path, json.dumps(blob).encode())
    if not existing:
        (folder / "s8-cash.pending").unlink()


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty() or not sys.flags.isolated or sys.argv[1:] not in (["existing"], ["pair"]):
        return "请本人在 Mini 私人终端使用隔离解释器，指定 existing 或 pair。"
    source = Path(__file__).resolve().parents[1]
    base = Path.home() / "Library/Application Support/WealthPilotProd"
    if source != (base / "current/code").resolve(strict=True):
        return "仅允许正式受控版本。"
    sys.path[:0] = [str(source), str(source/"backend")]
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        install(base / "config", base / "full-app/runtime-env.json", existing=sys.argv[1] == "existing")
    except FileExistsError:
        return "已有配置，原件保留。"
    except (Exception, KeyboardInterrupt):
        return "核验未通过。请检查账户、IP 白名单、权限或连通性。"
    return "同户、独立、权限检查通过。已私存，自动划转未启用。"


if __name__ == "__main__":
    message = main()
    print(message)
    sys.exit(0 if message.startswith("同户、") else 1)
