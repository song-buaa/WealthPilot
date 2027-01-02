"""Single committed S2 leg only. Same Quant identity. No generic caller-supplied route."""
from hashlib import sha256
from hmac import new
import json
from urllib.parse import urlencode

from backend.services.broker_sync.binance.client import connect_spot_transport
from .binance_spot_execution import quant_configuration
from ..s2_execution import FLOW
from ..s2_runtime import command
from ..spot_sizing import number


def _route(row):
    op, leg = row["action"], row["intent"]
    if (row["state"]!="CLAIMED" or op not in FLOW or not leg.get("cash_pin")
            or not leg.get("earn_ref") or leg["sequence"]!=0 or type(leg["amount"]) is not str
            or number(leg["amount"],positive=True)%number(".00000001")
            or leg["amount"]!=format(number(leg["amount"]),"f")):
        raise ValueError("S2_WALLET_COMMAND_REJECTED")
    verb, path, args = command(row)
    return verb, path, args


class QuantWallet:
    """Original host's narrow capability. No arbitrary keys, retries, venue, product or destination."""

    def __init__(self,factory,owner):
        self._factory=factory
        self._owner=owner.copy()

    def send_once(self,row,*,clock,check):
        from ..s2_shared_dispatch import _authorized
        from ..s2_native_reader import _require
        from ..s2_allocation import _unique_fields
        cfg=quant_configuration()
        _require(row["owner"]==self._owner and cfg.account_id==self._owner[1]
                 and cfg.https_connect_port)
        verb,route,params=_route(row)
        # The durable owner consumer is the sole source of a new claim.
        # Reconstruct a closed request and verify it against that exact row
        # again after signing. One durable POST token also survives restart.
        start=clock()
        ms=min(row["intent"]["expiry"]-start, 3000)
        _require(row["claimed_at"]<=start and ms>0 and check() is True)
        data=urlencode(sorted(dict(params,timestamp=start,recvWindow=ms).items()))
        signed=data+"&signature="+new(cfg.api_secret.encode(),data.encode(),sha256).hexdigest()
        headers={"X-MBX-APIKEY":cfg.api_key,"Accept":"application/json"}
        from ..s2_shared_dispatch import reserve_transport
        reserve_transport(self._factory,self._owner,row,clock=clock)
        _require(quant_configuration()==cfg and _authorized(row,clock) and check() is True
                 and start<=clock()<start+ms)
        try:
            code,_,raw=connect_spot_transport(cfg,verb,route,signed,headers,timeout=5)
            _require(code==200)
            outcome=json.loads(raw,object_pairs_hook=_unique_fields)
            _require(isinstance(outcome,dict))
            return outcome
        except (OSError,TypeError,ArithmeticError,ValueError,RuntimeError):
            raise ConnectionError("S2_FUNDING_ACK_UNKNOWN") from None
