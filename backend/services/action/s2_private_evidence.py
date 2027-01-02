"""Same-process Owner receipts for the unarmed manual host, never a remote control."""
from .s2_astar import METHOD, MANUAL_PREFUND, MANUAL_PREFUND_CAP, ORDER_OPERATIONS
from .s2_execution import FINAL, ledger
from .s2_runtime import m6_priority
from .s2_readiness import preflight, region_original
from .s2_owner_inputs import FUNDING_WINDOW_MS, _require_authority, project_entry_book
from .spot_sizing import fingerprint, number


class ManualEvidence:
    """Use the same ledger, frozen batch, allocation and original venue scope on each check."""

    def __init__(self, factory, owner, *, clock, readers, snapshot, positions):
        self.factory = factory
        self.owner = owner.copy()
        self.clock = clock
        self.readers = readers
        self.snapshot = snapshot
        self.positions = positions
        self.recovery_only = False
        self._cut = None
        self._receipt = self._plan = self._pending = self._reservation = None

    def connected(self, scope, at):
        return (type(scope) is list and scope == self.owner and type(scope[0]) is int and type(at) is int
                and 0 <= self.clock()-at <= 2000 and bool(region_original(scope, at)))

    def approved(self, scope, method, at):
        if self.recovery_only or method != METHOD or not self.connected(scope, at):
            return False
        auth = self.readers.authority_read(scope.copy(), at)
        _require_authority(scope, auth, at)
        return (auth["funding_mode"] == MANUAL_PREFUND and auth["operations"] == list(ORDER_OPERATIONS)
                and number(auth["cap_usdt"], positive=True) <= MANUAL_PREFUND_CAP
                and preflight(self.factory, scope, at) == "LOCAL_ONLY")

    def entry_gate(self, owner, ref, at):
        return (self.approved(owner,METHOD,at)
                and self.readers.authority_read(owner.copy(),at)["authorization_ref"] == ref)

    def batch(self):
        from .s2_allocation import bind_dynamic_readers
        self._current = None
        self._cut = self._receipt = self._plan = self._reservation = None
        at = self.clock()
        owner = self.owner.copy()
        auth = self.readers.authority_read(owner, at)
        if not self.entry_gate(owner, auth["authorization_ref"], at):
            raise ValueError("S2_CASE_CHANGED_BEFORE_CAPTURE")
        original = self.snapshot()
        hooks = bind_dynamic_readers(self.factory, owner, clock=self.clock, read_once=lambda:original)
        native = hooks["native_read"](owner, auth)
        allocation = hooks["allocation_read"](owner, auth, native)
        now = self.clock()
        book, source = project_entry_book(owner, now=now, authority=auth, native=native, allocation=allocation)
        if (m6_priority(now, book["m6_gap"], book["m6_pending"])
                or self.readers.authority_read(owner, now) != auth or not 0 <= now-native["observed_at"] <= FUNDING_WINDOW_MS):
            raise ValueError("S2_READBACK_UNSETTLED")
        self._current = native, allocation, original
        self._cut = book, source
        return original

    def has_own_risk(self, now):
        """A restart with journaled risk can never take the flat startup path."""
        with self.factory() as db, db.no_autoflush:
            rows = ledger(db, self.owner)
        active = [r for r in rows.values() if r["state"] not in FINAL]
        if not active:
            return False
        from .s2_execution import FLOW
        if len(active) == 1 and active[0]["action"] in FLOW:
            leg, = active
            intent = leg["intent"]
            key = fingerprint([self.owner, METHOD, intent["sample_id"], leg["action"], 0])
            if (leg["owner"] != intent["owner"] or leg["owner"] != self.owner
                    or intent["method"] != METHOD or not intent["cash_pin"]
                    or leg["state"] not in {"ACCEPTED","CLAIMED"}
                    or leg["key"] != key or leg["client_id"] != "s2-"+key[:29]
                    or type(leg["claimed_at"]) is not int or not 0 < leg["claimed_at"] <= now):
                raise ValueError("S2_WALLET_RESTART_CONFLICT")
            self.recovery_only = True
            self._entry_recovery = {key}
            return True
        self._entry_recovery = {r["key"] for r in active if r["action"] == "ENTRY" and r["state"] == "CLAIMED"}
        if len(self._entry_recovery) != len(active):
            self._entry_recovery.clear()
        from .s2_protection_case import pair
        from .s2_external_exit import match
        from .s2_cancel_receipt import pair as canceled_pair
        if len(active)==2 and (pair(rows) or match(rows) or canceled_pair(active, self.owner)):
            self._entry_recovery = {r["key"] for r in active}
        if (len(active)==3 and {r["action"] for r in active}=={"ENTRY","STOP","TAKE"}
                and len({r["intent"]["sample_id"] for r in active})==1
                and all(r["state"]=="ACCEPTED" and r["intent"].get("shared_release") for r in active)):
            self._entry_recovery={r["key"] for r in active}
        self.recovery_only = True
        # Unknown results go to the venue's original query-only recovery.
        # No trade is authorized by registration. New risk stays latched off
        # until another independent flat startup passes in full.
        for row in active:
            intent = row["intent"]
            key = fingerprint([self.owner, METHOD, intent["sample_id"], row["action"], intent["sequence"]])
            if (intent.get("funding_mode") != MANUAL_PREFUND or intent["owner"] != self.owner
                    or intent["method"] != METHOD or row["owner"] != self.owner
                    or row["state"] not in {"CLAIMED", "ACCEPTED"} or row["key"] != key
                    or row["client_id"] != "s2-"+key[:29] or type(row["claimed_at"]) is not int
                    or not 0 < row["claimed_at"] <= now
                    or row["action"] not in {"ENTRY","STOP","TAKE","EXIT","CANCEL_ENTRY","CANCEL_PROTECTION"}):
                raise ValueError("S2_RESTART_SCOPE_UNVERIFIED")
        return True

    def resume_flat(self, scope, at):
        # A new natural cycle after restart must pass the original flat-host
        # startup checks. Never promote an unresolved or servicing account.
        if not self.recovery_only or scope != self.owner or not self.connected(scope, at):
            return not self.recovery_only
        with self.factory() as db:
            rows = ledger(db, scope)
            recovering = getattr(self, "_entry_recovery", set())
            if (not recovering or not recovering <= rows.keys()
                    or any(r["state"] not in FINAL for r in rows.values())
                    or any(rows[k]["state"] == "RECONCILED" and rows[k]["action"] == "ENTRY" and "round_trip" not in rows[k] for k in recovering)):
                return False
            if any("round_trip" in rows[k] for k in recovering):
                root, = [rows[k] for k in recovering if "round_trip" in rows[k]]
                if len(recovering)!=3 or set(root["accepted_legs"])!=recovering:
                    return False
                # Before the normal independent flat startup, repeat only the
                # case-specific journal correlation, with no transport.
                from .s2_shared_close import replay_entry
                replay_entry(scope,rows,root)
            elif len(recovering) == 2 and all(rows[k]["state"] == "ZERO_FILL" for k in recovering):
                from .s2_cancel_receipt import verify_closed
                verify_closed(db, scope, [rows[k] for k in recovering])
            elif any(rows[k]["state"]=="R07_EXTERNAL_ONLY" for k in recovering):
                from .s2_external_exit import confirm
                confirm(rows, self.owner)
                if recovering != {k for k,v in rows.items() if v["state"]=="R07_EXTERNAL_ONLY"}:
                    return False
            elif any(rows[k]["state"]=="R07_RISK_ONLY" for k in recovering):
                from .s2_protection_case import validate_pair
                validate_pair(rows, scope)
                if recovering != {r["key"] for r in rows.values() if r["state"]=="R07_RISK_ONLY"}:
                    return False
        self.recovery_only = False
        try:
            if not self.approved(scope, METHOD, at):
                self.recovery_only = True
                return False
            self.check_startup()
            return True
        except Exception:
            self.recovery_only = True
            raise

    def original_entry(self, owner, entry, at):
        """Correlate only the original accepted entry. Never return an entry mandate."""
        leg, stamp = entry["intent"], entry["claimed_at"]
        key = fingerprint([owner, METHOD, leg["sample_id"], "ENTRY", 0])
        if (entry["owner"] != owner or entry["action"] != "ENTRY" or entry["state"] != "ACCEPTED"
                or leg["owner"] != owner or leg["method"] != METHOD or leg["sequence"] != 0
                or leg.get("funding_mode") != MANUAL_PREFUND or not entry.get("native_ref")
                or entry["key"] != key or entry["client_id"] != "s2-"+key[:29]
                or type(stamp) is not int or stamp > at or not leg["ready"] <= stamp < min(leg["ready"]+60000,leg["expiry"])):
            raise ValueError("S2_PRIOR_ENTRY_UNVERIFIED")
        # Read the existing unmodified file again, with the current active
        # policy and identity. Correlate this entry at its durable claim time;
        # the only document difference permitted since then is the clock.
        prior = self.readers.authority_read(owner.copy(), stamp)
        _require_authority(owner, prior, stamp)
        if "shared_release" in leg:
            from .s2_shared_entry import verify
            prior_cap = verify(owner,prior,stamp,leg["shared_release"],active=False)
        else:
            prior_cap = number(prior["cap_usdt"],positive=True)
            if prior_cap > MANUAL_PREFUND_CAP:
                raise ValueError("S2_ORIGINAL_MANDATE_CONFLICT")
        if (prior["authorization_ref"] != leg["authority"]
                or prior["funding_mode"] != MANUAL_PREFUND
                or prior["operations"] != list(ORDER_OPERATIONS)
                or not number(leg["liquid_cap"],positive=True) <= prior_cap):
            raise ValueError("S2_ORIGINAL_MANDATE_CONFLICT")
        return leg["authority"]

    def shared_idle_ready(self, auth, source, now):
        from .s2_shared_entry import FIELD, verify
        if FIELD not in source:
            return False
        verify(self.owner, auth, now, source[FIELD])
        return True

    def check_startup(self):
        try:
            self.batch()
            book, source = self._cut
            end = self.clock()
            auth = book["authority"]
            if (not 0 <= end - source["as_of_ms"] <= FUNDING_WINDOW_MS
                    or not self.entry_gate(self.owner, auth["authorization_ref"], end)
                    or not number(book["principal"], positive=True)
                    or ((not number(book["available_after_reservations"]) or not number(book["eligible_cash"]))
                        and not self.shared_idle_ready(auth, source, end))
                    or book["occupied"] or not any(v["gate"] == "QUALIFIED" for v in book["venue"].values())):
                raise ValueError("S2_STARTUP_CUT_UNQUALIFIED")
        finally:
            self._current = None
            self._cut = self._receipt = self._plan = self._reservation = None

    def funding_receipt(self, scope, intent):
        if self._cut is None or scope != self.owner or intent["owner"] != scope:
            raise ValueError("S2_NO_SCOPED_CUT")
        book, proof = self._cut
        at = self.clock()
        auth = book["authority"]
        if (not 0 <= at-proof["as_of_ms"] <= FUNDING_WINDOW_MS or intent["authority"] != auth["authorization_ref"]
                or not self.entry_gate(scope, intent["authority"], at)
                or intent["funds_digest"] != fingerprint([str(book["principal"]), str(book["eligible_cash"]),
                                                        book["occupied"], proof])
                or number(intent["reserve"], positive=True) > number(book["eligible_cash"])):
            raise ValueError("S2_FUNDS_CUT_CONFLICT")
        if intent.get("shared_release") != proof.get("shared_release"):
            raise ValueError("S2_SETTLED_CAPITAL_CHANGED")
        if (book["venue"][intent["asset"]]["gate"] != "QUALIFIED"
                or number(intent["reserve"], positive=True) > number(book["available_after_reservations"])
                or not 0 <= self.clock()-proof["as_of_ms"] <= FUNDING_WINDOW_MS):
            raise ValueError("S2_RECEIPT_NOT_CURRENT")
        self._plan = intent.copy()
        self._receipt = dict(owner=scope.copy(), authority=intent["authority"], sample_id=intent["sample_id"],
                             asset="USDT", observed=proof["as_of_ms"], settled=True, m6_gap=book["m6_gap"],
                             m6_pending=book["m6_pending"], inflight=False, funding_mode=MANUAL_PREFUND,
                             owned_free_um=book["eligible_cash"], authority_expires=auth["expires_at"])
        return self._receipt | {"owner": scope.copy()}

    def contract_step(self, owner, asset, at):
        from .s2_native_reader import _check_body, _ROUTES
        from .s2_native_source import _capture
        from .brokers.binance_spot_execution import quant_configuration
        if not self.connected(owner,at):
            raise ValueError("S2_OFFLINE_OWNER")
        cfg = quant_configuration()
        if cfg.account_id != self.owner[1] or not cfg.https_connect_port:
            raise ValueError("S2_LOT_IDENTITY")
        raw = _capture(cfg, "venue", self.clock, at, owner, fingerprint([owner,asset,at]), window_ms=2000)
        body = _check_body(raw, _ROUTES["venue"])
        item, = [s for s in body["symbols"] if s["symbol"] == asset+"USDT"]
        lot, = [x for x in item["filters"] if x["filterType"] == "LOT_SIZE"]
        market, = [x for x in item["filters"] if x["filterType"] == "MARKET_LOT_SIZE"]
        if (item["baseAsset"] != asset or item["quoteAsset"]!="USDT" or item["contractType"] != "PERPETUAL"
                or item["status"]!="TRADING" or number(lot["stepSize"],positive=True)%number(market["stepSize"],positive=True)):
            raise ValueError("S2_VERIFIED_STEP_MISSING")
        return dict(owner=owner.copy(), asset=asset, method=METHOD, observed_at=at,complete=True,step=lot["stepSize"])

    def owner_guard(self, scope, digest, action, at):
        # Independent of the plan: only the exact original reservation may be
        # observed between its local recheck and the pre-transport recheck.
        with self.factory() as db, db.no_autoflush:
            rows = ledger(db, scope)
        if scope != self.owner or not self.connected(scope, at):
            raise ValueError("S2_SESSION_SCOPE")
        if action == "ENTRY":
            if self._receipt is None or self._cut is None or self._plan is None:
                raise ValueError("S2_FUNDING_UNVERIFIED")
            book, _ = self._cut
            original = self._receipt
            completed_intent = self._plan | dict(quantity=self._plan["qty"], remaining_short="0",
                                                 wallet_digest=fingerprint(original))
            if (digest != fingerprint(completed_intent)
                    or not 0 <= at-original["observed"] <= FUNDING_WINDOW_MS
                    or book["occupied"] or m6_priority(at,book["m6_gap"],book["m6_pending"])
                    or not self.entry_gate(scope, original["authority"], at)):
                raise ValueError("S2_LIQUIDITY_CHANGED")
            if any(r["state"] not in FINAL and r["state"] != "CLAIMED" for r in rows.values()):
                raise ValueError("S2_FOREIGN_OR_UNRESOLVED")
            before, self._reservation = self._reservation, None
            self._reservation = self.recheck(rows, scope, digest, action, at, original["observed"], before)
            proof = dict(authority=original["authority"],observed_at=original["observed"],
                         m6_pending=book["m6_pending"],m6_gap=book["m6_gap"],
                         funds_digest=self._plan["funds_digest"],
                         wallet_digest=fingerprint(original))
        else:
            proof = self.recovery(scope, rows, action, digest, at)
        return proof | dict(owner=scope.copy(),method=METHOD,action=action,intent_digest=digest,
                            complete=True,exclusive=True,unknown=False,passed=True)


    @staticmethod
    def recheck(rows, owner, digest, action, at, observed, pending):
        # The native adapter checks twice. The second call occurs after the
        # committed reservation. Never treat a previously claimed exit as a
        # fresh position, nor re-send an unknown operation after restart.
        from threading import get_ident
        claims = [row for row in rows.values() if row["state"] == "CLAIMED"]
        if claims:
            if len(claims) != 1 or pending is None:
                raise ValueError("S2_QUERY_ONLY")
            prior, before, recorded, captured, thread = pending
            current = claims[0]
            key = fingerprint([owner, METHOD, current["intent"]["sample_id"], action, current["intent"]["sequence"]])
            if (type(current["claimed_at"]) is not int or not recorded <= current["claimed_at"] <= at):
                if action in {"STOP", "TAKE"}:
                    import logging
                    logging.getLogger("uvicorn.error.s2_wire").error(
                        "component=s2_wire code=PROTECTION_RESERVATION_TIME_INVALID")
                raise ValueError("S2_PRIOR_CLAIM_UNRESOLVED")
            if (prior != digest or captured != observed or current["action"] != action or current["owner"] != owner
                    or current["key"] != key or current["client_id"] != "s2-"+key[:29]
                    or fingerprint(current["intent"]) != digest or thread != get_ident()
                    or not 0 <= at-observed <= (FUNDING_WINDOW_MS if action == "ENTRY" else 2000)
                    or fingerprint({k:v for k,v in rows.items() if k != key}) != before):
                raise ValueError("S2_PRIOR_CLAIM_UNRESOLVED")
            return None
        return digest, fingerprint(rows), at, observed, get_ident()

    def recovery(self, owner, rows, action, digest, at):
        from .s2_runtime import service_tick
        from .s2_manual_host import restore_owned

        if action not in {"CANCEL_ENTRY", "CANCEL_PROTECTION", "STOP", "TAKE", "EXIT"}:
            raise ValueError("S2_RECOVERY_SCOPE")
        prior, self._pending = self._pending, None
        if any(r["state"] == "CLAIMED" for r in rows.values()):
            if prior is None:
                raise ValueError("S2_QUERY_ONLY")
            reservation, proof = prior
            self.recheck(rows, owner, digest, action, at, proof["observed_at"], reservation)
            root = rows[proof["root_key"]]
            if self.original_entry(owner, root, at) != proof["authority"]:
                raise ValueError("S2_RECOVERY_AUTHORITY_CHANGED")
            return proof
        for entry in rows.values():
            if entry["action"] != "ENTRY" or entry["state"] != "ACCEPTED":
                continue
            leg = entry["intent"]
            if leg.get("funding_mode") != MANUAL_PREFUND or leg["owner"] != owner or leg["method"] != METHOD:
                continue
            if self.original_entry(owner, entry, at) != leg["authority"]:
                continue
            # Overlap the independent public LOT_SIZE GET with the native cut.
            # Only this thread touches the ledger, claims, approval or transport for orders.
            from concurrent.futures import ThreadPoolExecutor
            start = self.clock()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.contract_step, owner.copy(), leg["asset"], start)
                snapshot = self.positions(owner.copy(), entry["key"])
                lot = future.result()
            if (lot["owner"] != owner or lot["asset"] != leg["asset"] or lot["method"] != METHOD
                    or lot["complete"] is not True or type(lot["observed_at"]) is not int or not 0<=start-lot["observed_at"]<=2000
                    or not 0 <= self.clock()-start <= 2000):
                raise ValueError("S2_RECOVERY_CUT_EXPIRED")
            step = lot["step"]
            facts = restore_owned(self.factory, owner, entry, snapshot | {"quantity_step":step}, self.clock())
            fact = facts["position"]
            tick = service_tick(leg, fact, now=self.clock(), paused=True, m6_gap="0",
                                managed=True, step=step, net_release="0")
            desired = tick.get("operation")
            if desired and desired == action:
                scoped = leg | dict(quantity=tick["params"]["quantity"], sequence=tick["sequence"],
                                    remaining_short=fact["position"])
            elif tick["action"] in {"CANCEL_ENTRY","CANCEL_OWN_SIBLING"}:
                target, = [r for r in rows.values() if r["state"]=="ACCEPTED"
                           and r["client_id"]==tick["cancel_id"] and r["intent"]["sample_id"]==leg["sample_id"]]
                if action != ("CANCEL_ENTRY" if tick["action"]=="CANCEL_ENTRY" else "CANCEL_PROTECTION"):
                    continue
                scoped = leg | dict(cancel_of=target, sequence=fact["revision"])
            else:
                continue
            if fingerprint(scoped)==digest:
                proof = dict(authority=leg["authority"], observed_at=min(lot["observed_at"],start,fact["at"]), recovery_only=True, root_key=entry["key"])
                self._pending = self.recheck(rows,owner,digest,action,at,proof["observed_at"],None), proof.copy()
                return proof
        raise ValueError("S2_RECOVERY_UNVERIFIED")
