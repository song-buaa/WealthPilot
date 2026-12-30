"""Live public-only continuity witness. No simulated journal, account, signal or order access."""
from decimal import Decimal
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import stat
import sys
import tempfile
import threading
import time

BASE = Path.home() / "Library/WealthPilotS8"
ORIGINAL = BASE / "r36"
DEST = BASE / "s2-observe"
FEED = "0e26768dac4169cb01f416492fd4bee48cbb4590dcfae42d9af3b9013704e321"
DETECTOR = "49ea8545c55802a6008e3fc626fca868035b449c06eb6f44fdb57010e1005448"


def clock():
    return time.time_ns() // 1_000_000


class Continuity:
    """Every new session needs both sockets, the entire basket and a fresh warm interval."""
    def __init__(self, assets, feed):
        self.assets, self.feed = frozenset(assets), feed
        self.marks, self.trades, self.books = {}, {}, {}
        self.since = None
        self.depth_times = {}
        # Separate sequence spaces: never put a delta ID into the top-five cursor.
        self.deltas = {}
        self.boundaries = {}

    @staticmethod
    def _levels(rows):
        values = []
        for price, size in rows:
            p, q = Decimal(price), Decimal(size)
            if not p.is_finite() or not q.is_finite() or p <= 0 or q < 0:
                raise ValueError("invalid delta level")
            values.append((p, q))
        return values

    def _outside(self, asset, book):
        # A one-sided deep edit can attest that the five best levels on
        # BOTH sides are unchanged only while the entire chain stays outside.
        if asset not in self.boundaries:
            return False
        floor, ceiling = self.boundaries[asset]
        return (all(p < floor for p, _ in self._levels(book["bids"])) and
                all(p > ceiling for p, _ in self._levels(book["asks"])))

    def _delta(self, data, received):
        asset, book = self.feed.normalize_depth(data)
        previous = self.deltas.get(asset)
        version, stamp = book["version"], book["at"]
        if (asset not in self.assets or not -1000 <= received-stamp <= 5000
                or not 0 <= book["previous"] < version or not 0 < int(data["U"]) <= version
                or (previous and (previous[0] != book["previous"] or stamp < previous[1]))):
            raise ValueError("delta gap")
        # Anchor the first delta to a genuine partial snapshot. The
        # overlapping frame itself is never a replacement for the snapshot.
        anchor = self.books.get(asset)
        linked = bool(previous and previous[2]) or (
            anchor is not None and (book["previous"] == anchor or version == anchor)
        )
        self.deltas[asset] = version, stamp, linked
        if not linked or version <= anchor:
            return
        if not book["asks"] and not book["bids"]:
            raise ValueError("empty delta")
        if not self._outside(asset, book):
            self.boundaries.pop(asset, None)
            return
        self.depth_times[asset] = max(self.depth_times[asset], stamp)

    def accept(self, channel, data, received, at):
        kind = data["e"]
        if not 0 <= at-received <= 2000 or not -1000 <= received-data["E"] <= 5000:
            raise ValueError("stale")
        if channel == "diff" and kind == "depthUpdate":
            self._delta(data, received)
            return
        if channel == "public" and kind == "depthUpdate":
            asset, book = self.feed.normalize_depth(data)
            previous = self.books.get(asset)
            if (not book["asks"] or not book["bids"] or not -1000 <= received-book["at"] <= 5000
                    or (previous and (book["previous"] != previous or book["version"] <= previous))):
                raise ValueError("book gap")
            self.books[asset] = book["version"]
            self.boundaries.pop(asset, None)
            if len(book["bids"]) == len(book["asks"]) == 5:
                bids = self._levels(book["bids"])
                asks = self._levels(book["asks"])
                if (min(q for p, q in bids+asks) <= 0 or
                        not all(x[0] > y[0] for x,y in zip(bids, bids[1:])) or
                        not all(x[0] < y[0] for x,y in zip(asks, asks[1:])) or
                        bids[0][0] >= asks[0][0]):
                    raise ValueError("invalid partial book")
                self.boundaries[asset] = bids[-1][0], asks[-1][0]
            self.depth_times[asset] = max(self.depth_times.get(asset, 0), book["at"])
            delta = self.deltas.get(asset)
            if delta and delta[0] == book["version"]:
                self.deltas[asset] = delta[0], delta[1], True
        elif channel == "market" and kind == "markPriceUpdate":
            asset, mark = self.feed.normalize_mark(data)
            if mark["at"] < self.marks.get(asset, 0):
                raise ValueError("mark regression")
            self.marks[asset] = mark["at"]
        elif channel == "market" and kind == "aggTrade":
            asset, seq, trade = self.feed.normalize_trade(data)
            previous = self.trades.get(asset)
            if ((previous and (seq != previous[0]+1 or trade["first"] <= previous[1]))
                    or trade["last"] < trade["first"] or not -1000 <= received-trade["time"] <= 5000):
                raise ValueError("trade gap")
            self.trades[asset] = seq, trade["last"]
        else:
            raise ValueError("unexpected channel")
        if asset not in self.assets:
            raise ValueError("outside pool")

    def report(self, at):
        pending = self.assets - (self.marks.keys() & self.trades.keys() & self.books.keys())
        if any(not -1000 <= at-stamp <= 5000 for stamp in self.depth_times.values()):
            raise ValueError("depth lost")
        if any(not -1000 <= at-stamp <= 5000 for stamp in self.marks.values()):
            raise ValueError("mark lost")
        if not pending and self.since is None:
            self.since = at
        return dict(version=1, observed=at, feed=FEED, assets=sorted(self.assets),
                    healthy_since=self.since, rewarm=sorted(pending), trade=len(self.trades),
                    depth=len(self.books), mark=len(self.marks), live_route=["market","public"],
                    hard_fault=False, storage_ok=True, armed=True)


def publish(data):
    fd, tmp = tempfile.mkstemp(dir=DEST, prefix=".s2-public-")
    try:
        with os.fdopen(fd,"w") as handle:
            json.dump(data,handle,separators=(",",":"),allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, DEST/"live-market.json")
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_frame(channel, frame):
    """The two public streams share a socket but never a sequence cursor."""
    data = frame["data"]
    if channel == "public":
        topic = frame["stream"]
        symbol = data["s"].lower()
        if topic == symbol + "@depth@100ms":
            return "diff", data
        if topic != symbol + "@depth5@100ms":
            raise ValueError("unexpected depth stream")
    return channel, data


def subscribe_depth(stream, assets):
    # Reuse the connected public WS; this process only witnesses continuity.
    params = [a.lower() + "usdt@depth@100ms" for a in sorted(assets)]
    stream.send(json.dumps(dict(method="SUBSCRIBE", params=params, id=1)))


def serve(assets, feed):
    """On failure drop both generations. Old messages never enter the next warmup."""
    events = queue.Queue(maxsize=5000)
    stop = threading.Event()

    def reader(channel):
        stream = None
        try:
            stream = feed.connect(assets,channel,timeout=5)
            awaiting = channel == "public"
            if awaiting:
                subscribe_depth(stream, assets)
            while not stop.is_set():
                frame = json.loads(stream.recv())
                if awaiting and frame == {"id": 1, "result": None}:
                    awaiting = False
                    continue
                route, data = read_frame(channel, frame)
                events.put_nowait((route, data, clock()))
        finally:
            stop.set()
            if stream:
                stream.close()

    monitor = Continuity(assets,feed)
    for route in ("public","market"):
        threading.Thread(target=reader, args=(route,), daemon=True).start()
    due, origin = 0, time.monotonic_ns()//1_000_000-clock()
    try:
        while not stop.is_set():
            event = events.get(timeout=5)
            at = clock()
            if abs(time.monotonic_ns()//1_000_000-at-origin)>1000:
                raise ValueError("clock changed")
            monitor.accept(*event,at)
            if at >= due and not stop.is_set():
                publish(monitor.report(at))
                due = at+1000
    finally:
        stop.set()
        publish(dict(version=1, observed=clock(), hard_fault=True))


def main():
    for path in (ORIGINAL, DEST):
        info = path.stat()
        if path.resolve(strict=True)!=path or info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o700:
            raise ValueError("private path required")
    with (DEST/".s2-feed.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name, digest in (("market_feed.py",FEED),("strategy.py",DETECTOR),
                             ("parameters.json","f64c52d7d5847eb97663059e3643881f74fd1f7531fc57a598488bba9c9f8343")):
            f = ORIGINAL/name
            if f.is_symlink() or hashlib.sha256(f.read_bytes()).hexdigest()!=digest:
                raise ValueError("upstream changed")
        publish(dict(version=1, observed=clock(), hard_fault=True))
        sys.path.insert(0,str(ORIGINAL))
        import market_feed
        import strategy
        if len(set(strategy.ASSETS)) != 21:
            raise ValueError("missing markets")
        try:
            serve(strategy.ASSETS,market_feed)
            return 1
        except Exception as failure:
            print("S2_MARKET_REWARM",type(failure).__name__,flush=True)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
