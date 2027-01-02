"""Isolated exact R07 data contract. Same risk disposition, no real account or dispatch."""
from copy import deepcopy
from decimal import Decimal

import pytest

from backend.services.action import s2_realized_bridge as bridge
from backend.services.action import s2_protection_case as case
from tests.test_s2_r07 import example, fixture, factory, OWNER, NOW, TRADES, HISTORY


@pytest.fixture
def cut(example, factory, monkeypatch):
    venue, live, root, _, pages, clock, calls = example
    for item in pages[case.INCOME]:
        item["time"]=NOW+55_000
    monkeypatch.setattr(case,"FILLS",case.seal([pages[HISTORY],pages[TRADES],pages[case.INCOME]]))
    monkeypatch.setattr(bridge,"FILLS",case.FILLS)
    observer=case.watcher()
    for _ in range(2):
        assert observer(venue,factory,OWNER,live(),lambda e:e==root) is False
        clock[0]+=case.MINUTE
    leg=bridge.released_entry(factory,OWNER)
    assert leg["state"]==case.RELEASED
    prep=NOW-2*3600000
    from backend.services.action.brokers import binance_spot_execution as spot
    monkeypatch.setattr(spot,"quant_configuration",lambda:venue.config)
    monkeypatch.setattr(bridge,"_page",lambda client,path,params:case._page(venue,path,params))
    sealed=bridge.read_settlement(OWNER,leg,prep,clock[0])
    proof=dict(closing_at=prep,operation="SPOT_TO_UM",amount="100",before={"um":"7"})
    def read(**kw):
        values=dict(factory=factory,owner=OWNER,proofs=[proof],through=clock[0],
                    original=Decimal(100),excluded=Decimal(7),balance=Decimal("106.88"),
                    available=Decimal("106.88"),history=dict(r07_close=sealed))
        return bridge.project(**(values | kw))
    return read,sealed,proof,live,calls


def test_snapshot_charge_once_and_no_ledger_writes(cut):
    read,proof,opening,live,calls=cut
    before=live()
    assert read()==read()==Decimal("99.88")
    assert live()==before
    assert all(verb=="GET" for verb,_ in calls)
    assert proof["start"]==opening["closing_at"]


@pytest.mark.parametrize("issue",["fee","extra","missing","swap","foreign","scope","time","wallet","other",
                                   "credit","hold","wrong_leg","zero","stale","missing_evidence","duplicate","age","cash_anchor","two_proofs","float_id","later_cut","sender_fake"])
def test_no_loss_guess_or_growth(cut,issue):
    read,proof,opening,live,_=cut
    before=deepcopy(live())
    patch={}
    if issue=="fee": proof["events"][0]["income"]="-0.03"
    if issue=="extra": proof["events"].append(proof["events"][0] | dict(incomeType="TRANSFER"))
    if issue=="missing": proof["events"].pop()
    if issue=="duplicate":proof["events"].append(proof["events"][0])
    if issue=="swap":proof["orders"].reverse()
    if issue=="foreign":proof["owner"]=[3,"other"]
    if issue=="scope":proof["trades"][0]["symbol"]="BTCUSDT"
    if issue=="time": proof["end"]+=1
    if issue=="wallet":patch.update(balance=Decimal("106.87"),available=Decimal("106.87"))
    if issue=="other":patch["excluded"]=Decimal(0)
    if issue=="credit":patch.update(balance=Decimal("107"),available=Decimal("107"))
    if issue=="hold":patch.update(available=Decimal("106.87"))
    if issue=="wrong_leg":opening["operation"]="UM_TO_SPOT"
    if issue=="zero":patch.update(original=Decimal("0.12"))
    if issue=="stale":proof["start"]+=1
    if issue=="age":
        proof["end"]=proof["start"]+30*86400_000
        patch["through"]=proof["end"]
    if issue=="cash_anchor":opening["before"]["um"]="0"
    if issue=="two_proofs":patch["proofs"]=[opening,opening]
    if issue=="float_id":proof["owner"][0]=float(OWNER[0])
    if issue=="later_cut":proof["end"]-=1
    if issue=="sender_fake":proof["flag"]=True
    if issue=="missing_evidence":patch.update(history={})
    with pytest.raises((ValueError,LookupError)):
        read(**patch)
    assert live()==before


def test_manual_prefund_remains_exact_without_r07_or_before_second_cut(example,factory):
    project=lambda actual,facts:bridge.project(factory,OWNER,[],NOW,Decimal(10),Decimal(2),
                                               Decimal(actual),Decimal(actual),facts)
    assert project(12,{})==Decimal(10)
    with pytest.raises(ValueError):project(11,{})
    with pytest.raises(ValueError):project(12,dict(r07_close={}))


@pytest.mark.parametrize("days", [29, 30, 91])
def test_income_window_continuity_and_replay(cut, factory, monkeypatch, days):
    read, original, _, live, _ = cut
    before = live()
    start = original["start"]
    end = start + days*86400_000
    seen = []

    def page(client, route, params):
        if route == HISTORY:
            return original["orders"]
        if route == TRADES:
            return original["trades"]
        assert route == case.INCOME
        lo, hi = params["startTime"], params["endTime"]
        assert lo == (seen[-1]+1 if seen else start)
        assert 0 <= hi-lo < 7*86400_000
        seen.append(hi)
        return [p for p in original["events"] if lo <= p["time"] <= hi]

    monkeypatch.setattr(bridge, "_page", page)
    entry = bridge.released_entry(factory, OWNER)
    proof = bridge.read_settlement(OWNER, entry, start, end)
    assert seen[-1] == end
    assert read(through=end, history={"r07_close":proof}) == Decimal("99.88")
    if days > 29:
        for broken in (proof["income_pages"][:-1], proof["income_pages"][::-1], []):
            with pytest.raises(ValueError):
                read(through=end, history={"r07_close":proof | {"income_pages":broken}})
        with pytest.raises(ValueError):
            read(through=end+1, history={"r07_close":proof | {"end":end+1}})
    assert live() == before


@pytest.mark.parametrize("realized,actual,cap",[("-0.20","106.68","99.68"),("0.20","107.08","99.88")])
def test_shared_close_without_wallet_moves(cut,factory,monkeypatch,realized,actual,cap):
    """A pre-funded shared ENTRY still has to consume its own income in the full reader."""
    from backend.services.action import s2_shared_close
    read,proof,_,_,_=cut
    final=bridge.released_entry(factory,OWNER)["review"]["recorded_at"]
    event=dict(time=final+1,incomeType="REALIZED_PNL",income=realized,tranId=400012,asset="USDT")
    assert event["time"] < proof["end"]
    proof["events"].append(event)
    def matched(db,owner,postings,terminal,through):
        assert db==factory and owner==OWNER and terminal==final and through==proof["end"]
        if postings.count(event)!=1:
            raise ValueError("unpaired close")
        return [x for x in postings if x!=event],Decimal(realized)
    monkeypatch.setattr(s2_shared_close,"replay_closes",matched)
    assert read(balance=Decimal(actual),available=Decimal(actual))==Decimal(cap)
    with pytest.raises(ValueError):
        read()
    proof["events"].pop()
    with pytest.raises(ValueError):
        read(balance=Decimal(actual),available=Decimal(actual))
