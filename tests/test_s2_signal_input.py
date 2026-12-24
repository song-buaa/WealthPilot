from hashlib import sha256
import json
from unittest.mock import Mock

import pytest

from backend.services.action import s2_signal_input as signals
from backend.services.action.s2_astar import HOUR, Plan
from backend.services.action.spot_sizing import fingerprint

T = 1000 * HOUR
PLAN = Plan("DOGE", sha256(f"DOGE:{T}:Astar".encode()).hexdigest()[:24],
            T, "1", "1.2", "0.7", "a" * 64, T + 120_000)
PACKET = ([], {"observed": T + 100_000, "sha256": "b" * 64})


@pytest.fixture
def spool(tmp_path, monkeypatch):
    folder = tmp_path / "signals"
    folder.mkdir(mode=0o700)
    observe = Mock(side_effect=lambda *args, asset, **kwargs: PLAN if asset == "DOGE" else None)
    monkeypatch.setattr(signals, "observe_live_prefix", observe)
    return folder, observe


def test_cross_process_contract_and_first_receipt_wins(spool):
    folder, observe = spool
    source = {"BTC": PACKET, "DOGE": PACKET}
    signals.publish_frozen_input(folder, object(), source, decision=T, clock=lambda: T + 120_000)
    path = folder / f"{T}.json"
    first = path.read_bytes()
    assert signals.read_frozen_input(folder, T, T + 180_000) == [PLAN]
    assert {call.kwargs["asset"] for call in observe.call_args_list} == set(source)
    with pytest.raises(FileExistsError):
        signals.publish_frozen_input(folder, object(), source, decision=T, clock=lambda: T + 120_000)
    assert path.read_bytes() == first
    with pytest.raises(FileNotFoundError):
        signals.read_frozen_input(folder, T + HOUR, T + HOUR + 180_000)


@pytest.mark.parametrize("observed", [119_999, 180_000])
def test_out_of_window_does_not_call_detector(spool, observed):
    folder, observe = spool
    with pytest.raises(ValueError, match="PUBLICATION"):
        signals.publish_frozen_input(folder, object(), {"DOGE": PACKET}, decision=T, clock=lambda: T + observed)
    observe.assert_not_called()
    assert list(folder.iterdir()) == []


def test_late_during_publish_discards_receipt(spool):
    folder, _ = spool
    clock = iter([T + 120_000, T + 179_999, T + 180_000])
    with pytest.raises(ValueError, match="PUBLICATION"):
        signals.publish_frozen_input(folder, object(), {"DOGE": PACKET}, decision=T, clock=lambda: next(clock))
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("offset", [179_999, 240_000])
def test_only_original_dispatch_minute(spool, offset):
    folder, _ = spool
    with pytest.raises(ValueError, match="DISPATCH"):
        signals.read_frozen_input(folder, T, T + offset)


@pytest.mark.parametrize("kind", ["corruption", "wrong_method", "future_quote", "wrong_plan", "btc_injection", "symlink"])
def test_invalid_receipts_rejected(spool, kind):
    folder, _ = spool
    signals.publish_frozen_input(folder, object(), {"DOGE": PACKET}, decision=T, clock=lambda: T + 120_000)
    path = folder / f"{T}.json"
    data = json.loads(path.read_bytes())
    if kind == "symlink":
        private_copy = folder / "previous"
        path.rename(private_copy)
        path.symlink_to(private_copy)
    else:
        data.pop("content_sha256")
        row = data["observations"]["DOGE"]
        if kind == "wrong_method":
            data["method"] = "changed"
        elif kind == "future_quote":
            row["acquired_at"] = T + 120_001
        elif kind == "wrong_plan":
            row["plan"]["asset"] = "ETH"
        elif kind == "btc_injection":
            data["observations"] = {"BTC": row}
        data["content_sha256"] = "c" * 64 if kind == "corruption" else fingerprint(data)
        path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        signals.read_frozen_input(folder, T, T + 180_000)


def test_known_no_setup_is_empty(spool):
    folder, _ = spool
    signals.publish_frozen_input(folder, object(), {"BTC": PACKET}, decision=T, clock=lambda: T + 120_000)
    assert signals.read_frozen_input(folder, T, T + 180_000) == []
