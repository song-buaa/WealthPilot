"""Isolated controls. No account, downloader, hosted notification or trading credentials."""
import json
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from backend.services.action import quant_ops as ops, quant_chat as chat, quant_review as review
from backend.services.action.s2_heartbeat import write_file
from tests.test_s8_s2_astar import factory
from tests.test_policy_integration import active


@pytest.fixture
def controls(tmp_path,monkeypatch):
    folder=tmp_path.resolve()/"controls"
    folder.mkdir(mode=0o700)
    key=Ed25519PrivateKey.generate()
    write_file(folder/"owner.json",dict(portfolio=7,instance="f"*32,fields=list(ops.DEFAULT),expires_at=2200000000,
        public_key=key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw).hex()))
    write_file(folder/"history.json",[])
    monkeypatch.setenv(ops.ENV,str(folder))
    def change(field,value,*,authority="a",now=1800000000):
        data=dict(allowed=True,binding=authority)
        args=dict(evidence=lambda:data,clock=lambda:now)
        ticket=ops.manage(7,field,value,**args)
        proof=ticket["candidate"],ticket["proposal"]["expires_at"],key.sign(ticket["signing_text"].encode()).hex()
        def commit(**options):
            return ops.manage(7,field,value,**(args|dict(proof=proof)|options))
        return commit,proof
    return folder,change


def test_stale_approval_scope_replay_concurrency_and_restore(controls):
    root,change=controls
    buy,a=change("m6_buy",False)
    sub,b=change("earn_subscribe",False)
    assert not json.loads((root/"history.json").read_bytes())
    with pytest.raises(ValueError):
        buy(proof=b)
    with pytest.raises(ValueError):
        buy(clock=lambda:a[1])
    with pytest.raises(ValueError):
        buy(evidence=lambda:dict(allowed=True,binding="b"))
    with pytest.raises(ValueError):
        buy(evidence=lambda:dict(allowed=False))
    with pytest.raises(BlockingIOError),ops.locked(root):
        buy()
    assert buy()["revision"]==1
    assert not ops.accepts(7,"m6_buy")
    assert ops.accepts(7,"earn_subscribe")
    assert all(not ops.accepts(8,field) for field in ["m6_buy","earn_subscribe","astar_entry"])
    with pytest.raises(ValueError):
        sub()
    assert change("m6_buy",True)[0]()["revision"]==2
    assert buy()["repeat"] and ops.accepts(7,"m6_buy")
    assert len(json.loads((root/"history.json").read_bytes()))==2
    (root/"history.json").write_text("[")
    assert not ops.accepts(7,"m6_buy")
    assert not ops.accepts(7,"earn_subscribe")
    assert not ops.accepts(7,"astar_entry")
    assert (root/"history.json").read_text()=="["


@pytest.mark.parametrize("field,value",[("m6_buy",1),("astar_entry","true"),("astar_limit_usdt",True),
    ("astar_limit_usdt",0),("astar_limit_usdt",106),("gldm_deviation_pct",-1),("leverage",1),
    ("policy",{}),("entry_window",10),("principal",42),("symbol","BTC"),("authority",True)])
def test_immutable_or_invalid(controls,field,value):
    with pytest.raises(ValueError):
        controls[1](field,value)


def test_limit_is_not_liquidity_or_an_exit(controls):
    root,change=controls
    assert ops.operational_limit(7,Decimal("105"))==105
    assert ops.operational_limit(7,Decimal("16.5"))==Decimal("16.5")
    change("astar_limit_usdt",80)[0]()
    assert ops.operational_limit(7,Decimal("105"))==80
    assert ops.operational_limit(7,Decimal("16.5"))==Decimal("16.5")
    assert not ops.accepts(7,"astar_entry",intent={"liquid_cap":"105"})
    assert ops.accepts(7,"astar_entry",intent={"liquid_cap":"80"})
    change("astar_entry",False)[0]()
    assert not ops.accepts(7,"astar_entry",intent={"liquid_cap":"20"})
    assert chat.directory_state(7)["runtime_receipt"]["ASTAR"] is not None


@pytest.mark.parametrize("weight,result",[("0","BELOW"),(".021","BELOW"),(".02100001","WITHIN"),
     (".03","WITHIN"),(".03899999","WITHIN"),(".039","ABOVE"),(".5","ABOVE")])
def test_gold_inclusive_boundaries(weight,result):
    assert review.gold_check(".03",weight,30)["result"]==result


def test_monthly_job_permission_expiry_and_no_order(controls,active):
    root,change=controls
    target,sha=review.active_gold(7)
    assert target==Decimal(".07") and sha  # synthetic ACTIVE deliberately differs from production
    sent=[]
    def notify(body):
        sent.append(body)
        return 1
    at=datetime(2027,1,1,1,30,tzinfo=timezone.utc)
    def reader(p,threshold,stamp):
        return review.gold_check(target,".09",threshold)|{"as_of":at.isoformat()}
    change("gldm_deviation_pct",25)[0]()
    for _ in range(2):
        review.monthly_review(7,now=at,reader=reader,sender=notify)
    assert len(sent)==1 and "手动" in sent[0]
    row=json.loads((root/review.RECEIPT).read_bytes())
    assert row["delivery"]=="API_ACCEPTED" and row["manual_only"] and row["month"]=="2027-01"
    review.monthly_review(7,now=at+timedelta(days=32),sender=notify)
    assert len(sent)==1 and json.loads((root/review.RECEIPT).read_bytes())["result"]=="UNKNOWN"


def test_active_policy_freshness_and_unrounded_amounts(active,monkeypatch):
    from contextlib import nullcontext
    from backend.services import allocation_service
    from backend.services.investment_policy import runtime
    at=datetime.now(timezone.utc)
    target,sha=review.active_gold(7)
    data={"target_ratio":str(target),"amount_cny":"910.00"}
    src=dict(as_of=at.isoformat(),expires_at=(at+timedelta(seconds=1)).isoformat(),snapshot_sha256="d"*64)
    session=SimpleNamespace(registered_assets=True,context=dict(policy_reference=dict(bundle_sha256=sha)),
        allocation_hierarchy=dict(secondary=dict(gold=data),status="QUALIFIED"),allocation_source=src,
        assets=SimpleNamespace(denominator_cny=Decimal(10000)))
    monkeypatch.setattr(allocation_service,"_assembled_policy_assets",lambda *a,**k:nullcontext(session))
    monkeypatch.setattr(runtime,"assets_qualified",lambda s,complete:complete)
    assert review.qualified_gold(7,30,at)["result"]=="ABOVE"
    data["amount_cny"]="909.9999"
    assert review.qualified_gold(7,30,at)["result"]=="WITHIN"
    for stamp in [at-timedelta(seconds=1),at+timedelta(seconds=1)]:
        with pytest.raises(ValueError):
            review.qualified_gold(7,30,stamp)
    session.registered_assets=False
    with pytest.raises(ValueError):
        review.qualified_gold(7,30,at)


def test_original_strategy_books_return_qualified_empty_separately(factory):
    with factory() as db:
        rows=chat.read_ledger(db,7,"test")
    assert rows["capital"] is None
    assert rows["earn"]["settled_principal_usdt"]=="0" and rows["earn"]["pending"] is False
    assert rows["inventory"]["trade_count"]==0 and rows["orders"]==[]
    assert rows["astar"]["active_requests"]==0

def test_earn_paused_does_not_interrupt_recovery_or_duplicate(controls,factory,monkeypatch):
    from backend.services.action import m6_earn_runtime as earn
    from backend.services.broker_sync.binance import sync_service
    controls[1]("earn_subscribe",False)[0]()
    monkeypatch.setattr(earn,"authority",lambda *a:{"mode":"AUTO"})
    monkeypatch.setattr(sync_service,"BinanceSyncService",lambda:SimpleNamespace(account_id="synthetic"))
    recover=Mock(return_value=True)
    monkeypatch.setattr(earn,"recover_pending",recover)
    no_order=Mock(side_effect=AssertionError("must not call wallet or subscribe"))
    monkeypatch.setattr(earn,"wallet",no_order)
    at=int(datetime(2028,5,2,2,10,tzinfo=timezone.utc).timestamp()*1000)
    assert earn.idle_tick(factory,7,"synthetic",clock=lambda:at)=="EARN_SUBSCRIBE_PAUSED"
    recover.assert_not_called()
    monkeypatch.setattr(earn,"journal",lambda *_:(0,0,"USDT",{"state":"CLAIMED"}))
    assert earn.idle_tick(factory,7,"synthetic",clock=lambda:at)=="EARN_RECONCILED"
    recover.assert_called_once()
    no_order.assert_not_called()


@pytest.mark.parametrize("side",["BUY","SELL"])
def test_pause_buy_keeps_sell_and_no_buy_funding(controls,factory,monkeypatch,side):
    from backend.services.action import m6_execution_job as job
    from tests.test_s8_m6_monthly import signal,WINDOW
    controls[1]("m6_buy",False)[0]()
    monkeypatch.setattr(job,"read_frozen",lambda *args:signal())
    monkeypatch.setattr(job,"prepare_monthly_policy",lambda *args,**kw:{"intent":dict(side=side,client_id="synthetic")})
    def abort(*args,**kw):
        raise AssertionError("blocked before live provider")
    eligible=Mock(return_value=False)
    monkeypatch.setattr(job,"matches",eligible)
    result=job.execute_once(factory,7,"synth",clock=lambda:WINDOW,policy_check=lambda _:True,
        evidence_reader=lambda *_:dict(snapshot=SimpleNamespace(account="synth",allocated_btc="0"),account_receipt={}),
        adapter_factory=abort,authority_reader=lambda *a,**k:{"authorization_ref":"spot"},fund_buy=abort)
    assert (result=="M6_BUY_PAUSED")== (side=="BUY")
    assert not ops.accepts(7,"m6_buy")
    assert ops.accepts(7,"earn_subscribe")


def test_astar_entry_paused_does_not_pause_existing_protection(factory,controls):
    from tests.test_s8_s2_astar import OWNER,NOW,intent,fact,claim,observe_result
    from backend.services.action import s2_scheduler
    import backend.services.action.quant_ops as control
    assert OWNER[0]==7
    controls[1]("astar_entry",False)[0]()
    req=intent()
    row=claim(factory,OWNER,req,"ENTRY",now=NOW,recheck=lambda:True)
    observe_result(factory,OWNER,row["key"],client_id=row["client_id"],state="ACCEPTED",
                   native_ref="7",proof={"client_id":row["client_id"],"native_ref":"7"})
    native=Mock()
    native.execute_once.return_value="ACCEPTED_CHECK"
    def restore(_):
        return {"m6_gap":None,"quantity_step":".001","net_release":"100",
                "position":fact(position=".3",entered=".3",entry_state="PARTIALLY_FILLED",revision=2)}
    def forbidden(*args):
        pytest.fail("no new risk while paused")
    s2_scheduler.run_cycle(factory,OWNER,native,clock=lambda:NOW,enabled=True,
        input_at=forbidden,restore=restore,qualify=lambda *args:True,status=lambda state:state)
    assert native.execute_once.call_count==1 and native.execute_once.call_args.args[3]=="STOP"
    assert not control.accepts(7,"astar_entry")


def test_read_only_original_month_and_inventory(factory):
    from tests.test_s8_m6_monthly import BASE,MONTHS,signal
    from backend.services.action import m6_signal_job as job
    from backend.services.action.models import AuditLog
    from backend.services.action.spot_sizing import canonical
    from dataclasses import asdict
    f=signal()
    record=dict(portfolio_id=7,account="test",opportunity=f.opportunity,method=job.METHOD,
                known_at=BASE+60000,observations=MONTHS,signal=asdict(f))
    with factory.begin() as db:
        db.add(AuditLog(event_type=job.EVENT,payload=canonical(record)))
    with factory() as db:
        data=chat.read_ledger(db,7,"test")
        assert data["signal"]["trend_long"] and data["signal"]["ma10_usdt"]=="59"
        assert not chat.read_ledger(db,8,"test")["signal"]


def test_scan_receipt_restart_and_fault_separation(tmp_path):
    now=1800000000000
    write_file(tmp_path/"s2-health.json",dict(observed_at=now,stream_ready=True,
         last_scan_window=now-200000,last_scan_completed_at=now-15000,scan="NO_SETUP",candidates=0,
         admission="waiting",risk="unknown",active_faults=[],pending_notifications=0))
    assert chat.pulse(tmp_path,now)["scan"]=="NO_SETUP"
    assert not chat.pulse(tmp_path,now+60001)["fresh"]


def test_original_windows_and_no_extra_jobs_when_off(monkeypatch):
    scheduler=Mock()
    monkeypatch.delenv(ops.ENV,raising=False)
    review.register_monthly(scheduler,7)
    scheduler.add_job.assert_not_called()
    assert ops.operations(7)==ops.DEFAULT
    assert chat.schedule("EARN", datetime(2027,1,1,2,1,tzinfo=timezone.utc))["next_window"].startswith("2027-01-02")
    assert chat.schedule("ASTAR",datetime(2026,12,31,23,4,tzinfo=timezone.utc))["next_window"].startswith("2027-01-01T00:03")



def test_status_serialized_boundary_offline_authenticated_mini_shape(controls,factory,monkeypatch,tmp_path):
    from tests.test_policy_colocated import bind_contract
    from backend.services.action import m6_authorization as spot, m6_earn
    from backend.services.action.models import AuditLog
    from backend.services.action.spot_sizing import canonical
    engine=factory.kw["bind"]
    db=__import__("pathlib").Path(engine.url.database)
    engine.dispose()
    db.chmod(0o600)
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(db)) as local:
        if not local.execute("SELECT 1 FROM sqlite_master WHERE name='portfolios'").fetchone():
            local.execute("CREATE TABLE portfolios(id INTEGER PRIMARY KEY)")
        local.execute("INSERT INTO portfolios(id,name) VALUES(7,'synthetic')" if len(local.execute(
            "PRAGMA table_info(portfolios)").fetchall())>1 else "INSERT INTO portfolios VALUES(7)")
        local.commit()
        assert local.execute("PRAGMA journal_mode=WAL").fetchone()==("wal",)
    ref=tmp_path/'db.json'
    bind_contract(db,ref)
    account="SYNTHETIC_ONLY"
    now=1800000000
    config=dict(database_path=str(db),portfolio_id=7,database_contract_path=str(ref))
    scope=dict(account=account,portfolio_id=7,strategy="M6",method=spot.METHOD,symbol="BTCUSDT",
               budget_basis=spot.BUDGET,enabled=True,approved_at="2020-01-01T00:00:00+00:00",
               approval_ref="SYNTHETIC_APPROVAL",schema=spot.SCHEMA,legacy_buy_order_refs=[])
    write_file(tmp_path/spot.NAME,scope)
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(ref))
    monkeypatch.setenv("WEALTHPILOT_DB_PATH",str(db))
    monkeypatch.setenv("WEALTHPILOT_QUANT_CHAT","owner")
    from app import database
    monkeypatch.setattr(database,"DB_PATH",str(db))
    with factory.begin() as tx:
        tx.add(AuditLog(event_type=m6_earn.EVENT,payload=canonical(dict(key="TEST",owner=[7,account],
            transfer=dict(operation="subscribe",amount="24",product="TEST"),state="SETTLED",spot_delta="-24",
            opening=dict(observed_at=now*1000-120000,earn_total="0",spot_free="44")))))
    result=chat.handle(config,"get_strategy_status",{},clock=lambda:now)
    with chat.scoped_reader(str(db),str(ref),7) as tx:
        raw=chat.read_ledger(tx,7,account)
        assert raw["inventory"] is not None,raw
    card=result["strategies"]
    assert card["M6"]["authority"]=="VALID" and card["M6"]["inventory"]["trade_count"]==0
    assert card["EARN"]["journal"]["implied_last_spot_free_usdt"]=="20"
    assert card["EARN"]["journal"]["implied_last_earn_usdt"]=="24"
    assert card["ASTAR"]["ledger"]["local_reserve_usdt"]=="0"
    assert account not in json.dumps(result,default=str)
    assert result["live_balances"]["available"]=="UNKNOWN"


def test_original_scheduler_version_freshness_and_readback(controls):
    root,change=controls
    jobs={}
    class Jobs:
        def get_job(self,key):
            return jobs.get(key)
        def add_job(self,fn,kind,**kwargs):
            jobs[kwargs["id"]]=SimpleNamespace(next_run_time=datetime.now(timezone.utc),run=fn)
    host=Jobs()
    review.register_monthly(host,7)
    ops.register_receipt(host,7)
    jobs["quant_gate_receipt"].run()
    import time
    now=int(time.time()*1000)
    assert chat.service_receipt(7,"GLDM",now)["registered"]
    assert chat.service_receipt(7,"M6",now)["registered"] is None
    assert chat.service_receipt(7,"GLDM",now+123000)["registered"] is None
    assert chat.service_receipt(8,"GLDM",now)["registered"] is None
    change("gldm_deviation_pct",35)[0]()
    assert not chat.consumer_version(7,"GLDM",chat.directory_state(7))["host_gate_observed"]
    captured=[]
    def consume(p,cutoff,now):
        captured.append(cutoff)
        return review.gold_check(".03",".03",cutoff)
    review.monthly_review(7,reader=consume,sender=lambda *_:pytest.fail("WITHIN must be silent"))
    assert captured==[35] and chat.consumer_version(7,"GLDM",chat.directory_state(7))["host_gate_observed"]


def test_evidence_requires_same_scope_on_commit_and_next_source_read(controls):
    folder,change=controls
    sign,proof=change("astar_limit_usdt",80)
    data=iter((dict(allowed=True,binding="a"),dict(allowed=True,binding="revoked")))
    with pytest.raises(ValueError):
        sign(evidence=lambda:next(data))
    assert not json.loads((folder/"history.json").read_bytes())
    sign()
    row=json.loads((folder/"history.json").read_bytes())[0]
    row["approval"]["after"]=105
    write_file(folder/"history.json",[row])
    assert ops.operational_limit(7,Decimal(105))==0
    assert not ops.accepts(7,"astar_entry")


def test_calendar_receipt_failed_delivery_only_once(controls):
    count=[]
    def capture(text):
        count.append(text)
        raise OSError("do not record this synthetic token")
    def row(_,threshold,at):
        return review.gold_check(".03",".04",threshold)|dict(as_of=at.isoformat())
    for _ in range(2):
        review.monthly_review(7,reader=row,sender=capture)
    receipt=(controls[0]/review.RECEIPT).read_text()
    assert len(count)==1 and "synthetic token" not in receipt
    assert json.loads(receipt)["delivery"]=="UNVERIFIED"


def test_private_read_mode_has_receipts_not_operational_authority(tmp_path, monkeypatch):
    from app import shared_sqlite
    from datetime import datetime
    root = tmp_path.resolve()
    root.chmod(0o700)
    contract = root/"contract.json"
    contract.write_text("{}")
    monkeypatch.setattr(shared_sqlite, "load_contract", lambda p: {"portfolio_id":7})
    monkeypatch.delenv(ops.ENV,raising=False)
    monkeypatch.setenv("WEALTHPILOT_SQLITE_CONTRACT",str(contract))
    monkeypatch.setenv("WEALTHPILOT_QUANT_CHAT","read")
    assert ops.directory() is None and ops.operations(7)==ops.DEFAULT
    assert chat.directory_state(7)["write_scope"]==[]
    engine=Mock()
    engine.get_job.return_value=SimpleNamespace(next_run_time=datetime.now(timezone.utc))
    review.register_monthly(engine,7)
    ops.register_receipt(engine,7)
    assert engine.add_job.call_count==2
    job,beat=engine.add_job.call_args_list
    assert (job.kwargs["day"],job.kwargs["hour"],job.kwargs["minute"])==(1,9,30)
    beat.args[0]()
    current=int(__import__("time").time()*1000)
    assert chat.service_receipt(7,"M6",current)["registered"] is True
    assert chat.service_receipt(8,"M6",current)["registered"] is None
    assert chat.service_receipt(7,"ASTAR",current+150000)["registered"] is None
    ops.cycle(7,"M6","M6_TARGET_ZERO_ALREADY_FLAT_EARN_UNRESOLVED")
    assert chat.cycle_receipt(7,"M6")["result"].endswith("EARN_UNRESOLVED")
    assert not list(root.glob("runtime-*")) and not (root/"owner.json").exists()
    sender=Mock()
    review.monthly_review(7,reader=lambda *a:dict(result="WITHIN"),sender=sender)
    assert json.loads((root/review.RECEIPT).read_bytes())["delivery"]=="NONE"
    sender.assert_not_called()
    root.chmod(0o755)
    assert chat.service_receipt(7,"GLDM",current)["registered"] is None
    assert ops.directory() is None and ops.operations(7)==ops.DEFAULT
