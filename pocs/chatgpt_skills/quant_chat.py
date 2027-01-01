"""Explicit private registration. The model never selects the approval verifier or host."""
from typing import Literal
from pydantic import StrictBool, StrictInt, StrictStr

FieldName = Literal["m6_buy", "astar_entry", "astar_limit_usdt", "earn_subscribe", "gldm_deviation_pct"]
OPERATIONS = {"get_strategy_status", "preview_strategy_config", "commit_strategy_config"}


def register(server, client, meta, *, writable=False):
    from mcp.types import ToolAnnotations
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    change = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)

    @server.tool(meta=meta, annotations=read,
                 description="统一查询 M6、Astar 双顶做空策略、USDT 活期和 GLDM 月检。分列配置、授权、时窗、运行证据、资金及异常。共享本金不可重复相加。未知收益和交易资格必须原样说明。无账户同步。")
    def get_strategy_status() -> dict:
        return client.call("get_strategy_status",{})

    @server.tool(meta=meta, annotations=read,
                 description="只读预览一个运营字段。布尔值仅控制新增；整数为已批范围内 USDT 上限或 GLDM 相对偏离百分点。完整展示新旧、影响、到期及 signing_text 给本人。不能代签，无交易、划款或授权变更。")
    def preview_strategy_config(field: FieldName, value: StrictBool | StrictInt) -> dict:
        return client.call("preview_strategy_config",dict(field=field,value=value))

    if writable:
        @server.tool(meta=meta, annotations=change,
                     description="仅在展示本次完整预览后，本人通过独立运营密钥签署原文并明确提交公签名时使用。原样提交 field/value/candidate/expires_at 及本人签名，不收私钥，拒绝普通口头确认。读回 PENDING 时说明待策略消费，超时只核原候选。仅限制原授权，绝不下单。")
        def commit_strategy_config(field: FieldName, value: StrictBool | StrictInt, candidate: StrictStr,
                                   expires_at: StrictInt, signature: StrictStr) -> dict:
            return client.call("commit_strategy_config",dict(field=field,value=value,candidate=candidate,
                               expires_at=expires_at,signature=signature))
