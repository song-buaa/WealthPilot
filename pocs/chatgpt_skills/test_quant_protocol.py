"""Real MCP transport, dedicated subprocess, disposable business database and owner signature."""
import asyncio
import json
import os
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mcp import Client

from tests.test_policy_integration import active
from tests.test_policy_colocated import bind_contract
from pocs.chatgpt_skills.test_policy_protocol import settings
from pocs.chatgpt_skills.server import create_server


def save(file,value):
    file.write_text(json.dumps(value))
    file.chmod(0o600)


def test_private_worker_end_to_end(active,monkeypatch):
    store,_,folder=active
    # Separate enrolled shared business store. Never use a demo trading workflow.
    import sqlite3
    db=folder/'data.sqlite'
    db.touch(mode=0o600)
    with sqlite3.connect(db) as session:
        session.executescript('PRAGMA journal_mode=WAL; CREATE TABLE portfolios(id INTEGER PRIMARY KEY); INSERT INTO portfolios VALUES(7);')
    db.chmod(0o600)
    receipt=folder/'db.json'
    bind_contract(db, receipt)
    conf=folder/'config.json'
    save(conf,dict(database_path=str(db),portfolio_id=7,database_contract_path=str(receipt)))
    save(folder/'m6-spot-authorization.json',{"account":"PRIVATE_TEST_ACCOUNT","portfolio_id":7})
    root=folder/'controls'
    root.mkdir(mode=0o700)
    key=Ed25519PrivateKey.generate()
    save(root/'owner.json',dict(portfolio=7,instance="a"*32,fields=["gldm_deviation_pct"],expires_at=int(time.time())+3000,
         public_key=key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw).hex()))
    save(root/'history.json',[])
    host=root/'scheduler.json'
    save(host,dict(portfolio=7,instance="a"*32,at=int(time.time()*1000),
                   registered={"GLDM":"2027-01-01T09:30:00+08:00"},reader="WP-QUANT-CHAT/1"))
    monkeypatch.setenv("WEALTHPILOT_QUANT_OPS_DIR",str(root.resolve()))
    params=settings(None,None)
    params.real_config=str(conf)
    params.e1_db_path=None
    params.e1_enable_writes=False
    params.prepare_config=None
    def decode(reply):
        assert not reply.is_error,reply.content
        return reply.structured_content or json.loads(reply.content[0].text)
    async def run():
        monkeypatch.setenv("WEALTHPILOT_QUANT_CHAT","read")
        async with Client(create_server(params),mode="legacy") as c:
            names={t.name for t in (await c.list_tools()).tools}
            assert "get_strategy_status" in names and "commit_strategy_config" not in names
            r=decode(await c.call_tool("get_strategy_status",{}))
            assert set(r["strategies"])=={"M6","EARN","ASTAR","GLDM"}
            assert r["strategies"]["GLDM"]["policy_target"]
            assert r["strategies"]["M6"]["authority"] != "VALID"
            assert r["strategies"]["GLDM"]["execution"]=="NEVER"
            assert r["strategies"]["M6"]["inventory"] is None
            assert "PRIVATE_TEST" not in json.dumps(r)
            info=decode(await c.call_tool("preview_strategy_config",dict(field="astar_limit_usdt",value=80)))
            assert not info["commit_allowed"] and "signing_text" not in info
        monkeypatch.setenv("WEALTHPILOT_QUANT_CHAT","owner")
        async with Client(create_server(params),mode="legacy") as c:
            names={t.name:t for t in (await c.list_tools()).tools}
            assert names["preview_strategy_config"].annotations.read_only_hint
            assert not names["commit_strategy_config"].annotations.read_only_hint
            request=dict(field="gldm_deviation_pct",value=28)
            preview=decode(await c.call_tool("preview_strategy_config",request))
            assert preview["proposal"]["before"]==30 and not json.loads((root/"history.json").read_bytes())
            sign=preview["signing_text"].encode()
            assert json.loads(sign)==preview["proposal"]
            cmd=request | dict(candidate=preview["candidate"], expires_at=preview["proposal"]["expires_at"])
            for invalid in (cmd|dict(signature="0"*128),cmd|dict(confirmed=True),
                            cmd|dict(value=29,signature=key.sign(sign).hex())):
                assert (await c.call_tool("commit_strategy_config",invalid)).is_error
            assert not json.loads((root/"history.json").read_bytes())
            cmd["signature"]=key.sign(sign).hex()
            host.rename(root/"offline")
            assert (await c.call_tool("commit_strategy_config",cmd)).is_error
            assert not json.loads((root/"history.json").read_bytes())
            (root/"offline").rename(host)
            saved=decode(await c.call_tool("commit_strategy_config",cmd))
            assert saved["effect_state"]=="PENDING_CONSUMER" and saved["readback"][request["field"]]==28
            again=decode(await c.call_tool("commit_strategy_config",cmd))
            assert again["repeat"] and again["revision"]==1
            current=decode(await c.call_tool("get_strategy_status",{}))
            assert current["strategies"]["GLDM"]["deviation_pct"]==28
            assert not current["strategies"]["GLDM"]["consumer_version"]["host_gate_observed"]
    before=db.read_bytes(),store.path.read_bytes()
    asyncio.run(run())
    assert before==(db.read_bytes(),store.path.read_bytes())
