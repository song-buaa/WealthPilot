"""Frozen Markdown revisions with approval carried by the release receipt."""
from hashlib import sha256
from decimal import Decimal
import difflib
import re
import unicodedata
from typing import Literal

from .btc_governance import BtcGovernance, verify_btc_scope
from pydantic import field_validator, model_validator

from backend.services.instruments.issuers import policy_target_identity

from .configuration import ConfiguredSnapshot, ConfiguredStrategicScope, from_snapshot, pct
from .contracts import REGISTERED_ASSETS, REGISTERED_LIQUID_ASSETS, REGISTERED_DENOMINATORS, Rule, SnapshotV2, SourceClause, digest, parse_snapshot
from .parser import Document, PolicyError

SCHEMA = "wp.policy.external.v1"
META = re.compile(
    r"^> \*\*(?:文档状态：|内容批准日期：|重要边界：\*\*本文件尚未发布到 WealthPilot)"
    r"|^> 配置来源 wp\.policy\.config\.v1 · SHA256 [0-9a-f]{64}。内容授权由独立正式发布凭据绑定。\s*$"
    r"|^(?:B3节点内容批准|美国核心股内容批准|BTC治理内容批准)："
)
DESCRIPTIVE_HEADING = "## 11. 非执行政策说明"


# Allow precisely this signed semantic migration. Rule paragraphs outside the
# listed fragments, including strategy weights and funding gates, stay frozen.
REGISTERED_SCOPE_EDITS = {
    '1.2': (
        ('所有组合目标及集中度比例，均以**全部合格可投资资产**为分母，不以单券商账户、某个权益子组合或个人净资产为分母。',
         '所有组合目标及集中度比例，均以**全部已登记非养老资产**为分母。统计范围限于用户登记的 API 同步及手工录入资产。每项真实资产仅计一次，系统外未登记资产不产生覆盖要求。'),
        ('生活现金、独立应急储备、明确用于偿还债务的款项、不属于可自由投资资产的养老金权益，与可投资资产分别核算。信用贷及其他负债单列；分母变化时必须重新计算剩余资产的实际占比。未取得合格持仓、养老金去重和资产来源数据时，不得假装精确。',
         '养老资产独立统计。生活现金、应急储备、偿债储备及住房公积金属于已登记非养老资产，纳入统计并保留原用途或取用限制。住房公积金为流动性受限资产，不自动视为可调度投资资金或可即时偿债资金。负债、融资及负现金余额独立披露，不计入正资产或扣减此分母。使用最近成功的券商数据与现有手工记录，按现行行情和每日汇率规则估值；来源缺失、身份或发布冲突、实际重复及未完成成交归集仍须披露或阻断相应结论。类别未核实的金额保留在分母并单列。统计纳入不授权交易或资金使用。分母变化时重新计算剩余资产的实际占比。'),
    ),
    '5.1': (
        ('生活应急现金、还款储备按实际生活和到期债务需求独立规划，不从投资账户的0%现金目标推断可以放弃应急储备。旧最低流动性比例及“极端子弹”机械要求不在新政策中继承。',
         '生活应急现金、还款储备按实际生活和到期债务需求独立规划，纳入第1.2节统计；其用途不变，不作为投资账户闲置交易现金占用预算。不从投资账户的0%现金目标推断可以放弃应急储备。旧最低流动性比例及“极端子弹”机械要求不在新政策中继承。'),
        ('只有经归属、可投资性、身份、可用性及估值等证据核验，符合原政策临时投资现金资格的部分，才可依本节现有现金约束及一级节点归属统计；不得因币种或策略标签自动计入稳健资产或合格分母。',
         '已登记稳定币按其真实身份和估值纳入第1.2节分母。归属、可投资性、身份、可用性及估值仍须符合原政策临时投资现金资格，方可计入本节现金约束及一级节点预算；不得因币种或策略标签自动归入稳健资产。'),
    ),
    '5.2': (
        ('此前未纳入系统的存量USDT，经核实归属及可投资性后纳入统一资产统计，不能重复认定为新增投资本金。',
         '此前未纳入系统的存量USDT完成真实归属核实并登记后，按第1.2节纳入统计，不能重复认定为新增投资本金。实际用于BTC配置仍须符合上述优先级及可投资资金要求。'),
    ),
}


LIQUID_SCOPE_EDITS = {
    "1.2": (
        (REGISTERED_SCOPE_EDITS["1.2"][0][1],
         "所有战略配置比例、目标偏离、直接持仓比例、发行人集中度、BTC经济敞口、交易现金比例及组合调整分析，均以"
         "**全部已登记、属于批准统计范围且具备合理交易或资金流动性的正资产**为分母。"
         "当前范围为老虎证券、IBKR（雪盈证券）、国金证券、Binance、招商银行朝朝宝、汇丰One。"
         "范围内真实证券、ETF、正交易现金、已登记数字资产与银行流动资金纳入；拟退出证券按实际持仓统计。"
         "新增账户依已登记身份、账户类型、资产归属、用途和流动性证据判断，歧义人工复核。"
         "每项真实资产仅计一次，系统外未登记资产不产生覆盖要求。"),
        (REGISTERED_SCOPE_EDITS["1.2"][1][1],
         "住房公积金、基本养老保险个人账户、企业年金、个人养老金及关联现金和投资产品、商业养老保险及其他独立退休保障资产"
         "排除于投资配置分母，按原口径纳入相应个人财富统计。公积金实际提取到账后按真实归属重新判断。"
         "养老资产即使位于投资平台也须排除及去重。统计范围内的生活现金、应急储备及偿债储备保持原用途。"
         "负债、融资及负现金余额独立披露，不计入或抵减正资产分母。使用最近成功的券商数据与现有手工记录，"
         "按现行行情和每日汇率规则估值；来源缺失、身份或发布冲突、实际重复及未完成成交归集仍须披露或阻断相应结论。"
         "范围已确认且金额已知的未分类资产保留在分母；范围或金额未知按实际影响披露。"
         "统计纳入不授权交易或资金使用。其他条款所称可投资资产、合格可投资资产及配置风险分母沿用本节定义。"
         "分母变化时重新计算剩余资产实际占比。\n\n"
         "一级实际金额等于增长及另类、稳健、已知非战略预算及未分类资产四项之和。增长及另类、稳健分别按完整分母"
         "比较70%和30%目标，已知非战略预算资产单列、不设目标；未分类金额单列，资格与影响按现行证据合同。"
         "严格超过5个百分点才触发同一合格快照一次组合人工复核。"),
    ),
    "5.1": (
        (REGISTERED_SCOPE_EDITS["5.1"][0][1],
         "银行流动资金、生活现金、应急储备及还款储备在符合第1.2节范围时纳入分母，保持原用途，"
         "不自动占用投资账户闲置交易现金预算或归入稳健资产。"
         "生活应急现金及还款储备按实际生活和到期债务需求独立规划。"
         "不从投资账户的0%现金目标推断可以放弃应急储备。旧最低流动性比例及“极端子弹”机械要求不在新政策中继承。"),
        ("已登记稳定币按其真实身份和估值纳入第1.2节分母。",
         "已登记稳定币按其真实身份、估值及第1.2节范围判断统计纳入。统计纳入、资金使用、临时现金资格及BTC策略预算占用分别判断。"),
        ("不能拿证券市值直接证明明日可以支付人民币贷款。",
         "不能拿证券市值直接证明明日可以支付人民币贷款。未成交买单的资金占用不重复计入资产，未成交卖单不提前释放资金。"),
    ),
    "5.2": (
        ("不因BTC低配自动出售其他资产、新增负债或调拨资金。",
         "不因BTC低配自动出售其他资产、新增负债或调拨资金。\n\n"
         "统计纳入本身不授予投资资金资格、调拨或交易权限。分母内资金划转、证券买卖及换汇仅反映实际费用、"
         "汇率和估值损益，不形成虚构资产增减或重复认定新增本金。分母内资金偿债使投资资产和负债同时减少，"
         "分母外资金偿债不直接减少投资分母。"),
    ),
    "8": (
        ("偿还信用贷会减少可投资资产分母，使剩余美国直接个股的集中度被动上升。",
         "使用分母内资金偿还信用贷才直接减少投资配置分母，并可能使剩余美国直接个股的集中度被动上升。"
         "当前约20%的实际固收配置属于过渡安排，30%长期稳健目标不变，另无新增强制调仓规则。"),
    ),
}


def registered_scope_sections(old, edits=REGISTERED_SCOPE_EDITS):
    """Return exactly the authorized section replacements for this transition."""
    sections = {}
    for key, replacements in edits.items():
        value = old.ref(key).text
        for previous, updated in replacements:
            if value.count(previous) != 1:
                raise PolicyError("REGISTERED_SCOPE_PREDECESSOR_MISMATCH")
            value = value.replace(previous, updated, 1)
        sections[key] = value.rstrip("\n")
    return sections


class ExternalSnapshot(ConfiguredSnapshot):
    schema_version: Literal["wp.policy.external.v1"] = SCHEMA
    content_approved_on: None = None
    inherited_content_approval_date: str

    @field_validator("content_approved_on")
    @classmethod
    def valid_date(cls, value):
        # The signed release carries the actual date for these bytes.
        return value


class ExternalBtcSnapshot(ExternalSnapshot):
    btc_governance: BtcGovernance

    @model_validator(mode="after")
    def verify_sources(self):
        verify_btc_scope(self)
        return self


def content_only(raw):
    """Produce a private editing starting point before the candidate is sealed."""
    return b"".join(line for line in raw.splitlines(keepends=True) if not META.match(line.decode("utf-8")))


def _issuer_thresholds(old, new, rules):
    before, after = old.table("6.1"), new.table("6.1")
    issuer_rules = [rule.rule_id for rule in rules.values() if rule.metric == "issuer_weight"]
    if len(before) != len(after) or len(before) != len(issuer_rules):
        raise PolicyError("UNSUPPORTED_POLICY_RULE_CHANGE")
    changes = {}
    expected = old.ref("6.1").text
    candidate = new.ref("6.1").text
    for rule_id, left, right in zip(issuer_rules, before, after, strict=True):
        rule = rules[rule_id]
        if len(left) != 3 or len(right) != 3:
            raise PolicyError("UNSUPPORTED_POLICY_RULE_CHANGE")
        if left == right:
            continue
        phrase = "严格超过" if rule.operator == "gt" else "达到或超过"
        expression = rf"({phrase})([0-9]+(?:\.[0-9]{{1,4}})?)%"
        old_value = re.search(expression, left[1])
        new_value = re.search(expression, right[1])
        if not old_value or not new_value or Decimal(old_value[2])/100 != rule.threshold:
            raise PolicyError("UNSUPPORTED_POLICY_RULE_CHANGE")
        # Only the number in the existing rule table cell can change.
        old_line = next(line for line in expected.splitlines() if left[0] in line and line.startswith("|"))
        new_line = re.sub(expression, lambda m: m[1]+new_value[2]+"%", old_line, count=1)
        expected = expected.replace(old_line, new_line, 1)
        changes[rule_id] = Decimal(new_value[2])/100
        if rule_id == "issuer.warning.default":
            expected = expected.replace("不重复按普通"+old_value[2]+"%规则", "不重复按普通"+new_value[2]+"%规则")
        if rule_id == "issuer.review":
            expected = expected.replace("\n"+old_value[2]+"%不是自动卖出", "\n"+new_value[2]+"%不是自动卖出")
            expected = expected.replace("达到"+old_value[2]+"%后，原则上", "达到"+new_value[2]+"%后，原则上")
            expected = expected.replace("达到"+old_value[2]+"%时", "达到"+new_value[2]+"%时")
    # Whitespace at the boundary can change when adding the descriptive section.
    if expected.rstrip("\n") != candidate.rstrip("\n"):
        raise PolicyError("UNSUPPORTED_POLICY_RULE_CHANGE")
    thresholds = {k:changes.get(k, rules[k].threshold) for k in issuer_rules}
    default, review = thresholds["issuer.warning.default"], thresholds["issuer.review"]
    if not 0 < default < review <= 1 or any(
            not default <= threshold < review for k, threshold in thresholds.items()
            if k not in {"issuer.warning.default", "issuer.review"}):
        raise PolicyError("INVALID_ISSUER_THRESHOLD_ORDER")
    return changes


# The editable ranges are bounded by the original protected text, never by
# proposed section numbers supplied by the operator.
MANUAL_GUIDANCE = {
    "5.1": ("settlement_and_pending_orders", "不能拿证券市值直接证明明日可以支付人民币贷款。",
            "\n\n银行流动资金、生活现金、应急储备及还款储备"),
    "5.3": ("short_term_funding", "也不假定负净资产时该公式仍有解释力。**\n\n", "\n\nBTC投资现阶段"),
    "7.2": ("pretrade_funding_check", "\n3. ", "\n4. "),
}


# Reviewed, directional pairs of SHA-256 over both complete Markdown sections.
# Never infer an equivalent grant from keywords, headings or an editing role.
REVIEW_GUIDANCE_REVISIONS = frozenset({
    # #408: exact PO text, Delivery #34 round 02. Private sources stay off Git.
    ("d7e13686177cfcd673650adbabe98a5095b682d57daddd102fee9029fca5c7c2",
     "10e2406bd124ba4c43bdd3616986e3160a242646eb1ee2564ba3b0d0a623c7b1"),
})


def _review_guidance(previous, proposed, old, new):
    def parts(raw, doc):
        lines = raw.splitlines(keepends=True)
        first, middle = doc.sections["7.1"]
        second, end = doc.sections["7.2"]
        if middle != second or "7.3" not in doc.sections or end != doc.sections["7.3"][0]:
            raise PolicyError("REVIEW_GUIDANCE_BOUNDARY_MISMATCH")
        block = b"".join(lines[first:end])
        body = block.rstrip(b"\n")
        return b"".join(lines[:first]), sha256(body).hexdigest(), block[len(body):] + b"".join(lines[end:])

    prefix, before, suffix = parts(previous, old)
    next_prefix, after, next_suffix = parts(proposed, new)
    if (prefix != next_prefix or suffix != next_suffix
            or (before, after) not in REVIEW_GUIDANCE_REVISIONS):
        raise PolicyError("REVIEW_GUIDANCE_REVISION_MISMATCH")
    return {label: {"before": old.ref(key).text, "after": new.ref(key).text}
            for key, label in (("7.1", "research_and_pending_review"), ("7.2", "pretrade_checklist"))}


def _manual_ranges(raw, document, changed):
    lines = raw.decode("utf-8").splitlines(keepends=True)
    result = {}
    for section in sorted(changed):
        label, left, right = MANUAL_GUIDANCE[section]
        if section == "5.3" and "原BTC长期配置及现货策略禁止使用" in document.ref(section).text:
            right = "\n\n原BTC长期配置及现货策略禁止使用"
        start, end = document.sections[section]
        text = "".join(lines[start:end])
        if text.count(left) != 1 or text.count(right) != 1:
            raise PolicyError("MANUAL_GUIDANCE_BOUNDARY_UNVERIFIED")
        begin, finish = text.index(left) + len(left), text.index(right)
        if begin >= finish:
            raise PolicyError("MANUAL_GUIDANCE_BOUNDARY_UNVERIFIED")
        result[label] = (len("".join(lines[:start])) + begin, len("".join(lines[:start])) + finish)
    return result


def _manual_guidance(old_raw, raw, old, new, changed):
    before, after = old_raw.decode("utf-8"), raw.decode("utf-8")
    before_ranges = _manual_ranges(old_raw, old, changed)
    after_ranges = _manual_ranges(raw, new, changed)

    def split(text, ranges):
        offset = 0
        fixed, editable = [], {}
        for label, (start, end) in sorted(ranges.items(), key=lambda pair: pair[1]):
            fixed.append(text[offset:start])
            editable[label] = text[start:end]
            offset = end
        fixed.append(text[offset:])
        return fixed, editable

    old_fixed, old_guidance = split(before, before_ranges)
    new_fixed, new_guidance = split(after, after_ranges)
    if old_fixed != new_fixed:
        raise PolicyError("MANUAL_GUIDANCE_PROTECTED_TEXT_CHANGED")
    for label, text in new_guidance.items():
        paragraphs = text.removeprefix("\n\n").split("\n\n")
        if (label == "pretrade_funding_check" and len(paragraphs) != 1
                or any(not re.fullmatch(r"(?:[^\W_]|[ ，。；、：！？（）《》“”‘’—–·./-])+", part)
                       or part != part.strip() or re.match(r"(?:[-]+(?: |$)|[0-9]+\. )", part)
                       for part in paragraphs)):
            raise PolicyError("MANUAL_GUIDANCE_PLAIN_PROSE_REQUIRED")
        # Separate BTC, asset qualification and budget topics have their own
        # protected contracts. Reject direct references even inside these slots.
        scoped = unicodedata.normalize("NFKC", text)
        scoped = re.sub(r"(?:不授权|不得|禁止)自动(?:融资(?:或自动交易)?|交易)(?=[，。、；]|$)", "", scoped)
        if re.search(r"BTC|比特币|Bitcoin|稳定币|USDT|USDC|衍生品|信用贷|永续|借币|分母|阈值|%"
                     r"|自动(?:平仓|融资|交易|下单)", scoped, flags=re.IGNORECASE):
            raise PolicyError("MANUAL_GUIDANCE_RESERVED_POLICY_TOPIC")
    return {label: {"before": value, "after": new_guidance[label]}
            for label, value in old_guidance.items() if value != new_guidance[label]}


def derive_revision(base, previous_philosophy, previous_policy, philosophy, policy, version, bindings):
    if not isinstance(base, SnapshotV2) or not philosophy.strip() or not policy.strip():
        raise PolicyError("VERSIONED_POLICY_BASE_REQUIRED")
    if content_only(philosophy) != philosophy or content_only(policy) != policy:
        raise PolicyError("APPROVAL_METADATA_MUST_BE_EXTERNAL")
    old_raw = content_only(previous_policy)
    old = Document(old_raw, sha256(old_raw).hexdigest(), "policy")
    new = Document(policy, sha256(policy).hexdigest(), "policy")
    if list(new.sections) not in (list(old.sections), [*old.sections, "11"]):
        raise PolicyError("UNSUPPORTED_POLICY_SECTION_CHANGE")
    if "11" in new.sections and new.ref("11").text.splitlines()[0] != DESCRIPTIVE_HEADING:
        raise PolicyError("DESCRIPTIVE_POLICY_SECTION_REQUIRED")
    if old.lines[:next(iter(old.sections.values()))[0]] != new.lines[:next(iter(new.sections.values()))[0]]:
        raise PolicyError("UNSUPPORTED_POLICY_PREAMBLE_CHANGE")
    changed = {section for section in old.sections.keys() - {"6.1", "11"}
               if old.ref(section).text.rstrip("\n") != new.ref(section).text.rstrip("\n")}
    denominator = base.allocation.denominator
    from .short_direction import NOTICE, ShortDirection, revised_policy
    from .independent_spot import IndependentSpotStrategy, EDITS as SPOT_EDITS, revised_policy as spot_revision
    from .strategy_earn import NOTICE as EARN_NOTICE, StrategyEarn, revised_policy as revise_earn
    earn_change = False
    short_change = False
    independent_change = False
    manual_guidance = {}
    if EARN_NOTICE.encode() in policy and getattr(base, "strategy_earn", None) is None:
        if philosophy != previous_philosophy or policy != revise_earn(old_raw) or not hasattr(base, "btc_governance"):
            raise PolicyError("STRATEGY_EARN_MUST_BE_STANDALONE")
        earn_change = True
    elif NOTICE.encode() in policy and getattr(base, "short_direction", None) is None:
        if philosophy != previous_philosophy or policy != revised_policy(old_raw):
            raise PolicyError("SHORT_SCOPE_MUST_BE_STANDALONE")
        short_change = True
    elif getattr(base,"independent_spot_strategy",None) is None and any(after.encode() in policy for _,after in SPOT_EDITS.values()):
        if philosophy!=previous_philosophy or policy!=spot_revision(old_raw) or not hasattr(base,"btc_governance"):
            raise PolicyError("INDEPENDENT_SPOT_SCOPE_MUST_BE_STANDALONE")
        independent_change=True
    elif denominator == REGISTERED_LIQUID_ASSETS and changed == {"7.1", "7.2"}:
        if philosophy != previous_philosophy or previous_policy != old_raw:
            raise PolicyError("REVIEW_GUIDANCE_MUST_BE_STANDALONE")
        manual_guidance = _review_guidance(old_raw, policy, old, new)
    elif denominator == REGISTERED_LIQUID_ASSETS and changed and changed <= MANUAL_GUIDANCE.keys():
        if philosophy != previous_philosophy:
            raise PolicyError("MANUAL_GUIDANCE_MUST_BE_STANDALONE")
        manual_guidance = _manual_guidance(old_raw, policy, old, new, changed)
        if not manual_guidance:
            raise PolicyError("MANUAL_GUIDANCE_CHANGE_REQUIRED")
    elif changed:
        if denominator == REGISTERED_ASSETS and changed == set(LIQUID_SCOPE_EDITS):
            edits, next_denominator = LIQUID_SCOPE_EDITS, REGISTERED_LIQUID_ASSETS
        elif denominator not in REGISTERED_DENOMINATORS and changed == set(REGISTERED_SCOPE_EDITS):
            edits, next_denominator = REGISTERED_SCOPE_EDITS, REGISTERED_ASSETS
        else:
            raise PolicyError("UNSUPPORTED_EXECUTABLE_POLICY_CHANGE")
        expected = registered_scope_sections(old, edits)
        if any(new.ref(key).text.rstrip("\n") != expected[key] for key in changed):
            raise PolicyError("UNSUPPORTED_EXECUTABLE_POLICY_CHANGE")
        if next_denominator == REGISTERED_LIQUID_ASSETS and (
                philosophy != previous_philosophy or old_raw != previous_policy
                or ("11" in new.sections and ("11" not in old.sections or new.ref("11").text != old.ref("11").text))):
            raise PolicyError("LIQUID_SCOPE_MUST_BE_STANDALONE")
        denominator = next_denominator
    prior_rules = {rule.rule_id: rule for rule in base.rules}
    changed_rules = _issuer_thresholds(old, new, prior_rules)
    if changed and (changed_rules or philosophy != content_only(previous_philosophy)):
        raise PolicyError("REGISTERED_SCOPE_MUST_BE_STANDALONE")

    ph_sha = sha256(philosophy).hexdigest()
    refs = {section: new.ref(section) for section in new.sections}
    refs["philosophy"] = SourceClause(document="philosophy", source_sha256=ph_sha, section="full",
        line_start=1, line_end=len(philosophy.splitlines()), text=philosophy.decode("utf-8"))
    rules = [Rule.model_validate(rule.model_dump() | {
        "policy_version":version, "source_clause":refs[rule.source_clause.section],
        "threshold":changed_rules.get(rule.rule_id, rule.threshold)}) for rule in base.rules]
    allocation = base.allocation.model_dump() | {"denominator":denominator,
        "source_clauses":{section:refs[section] for section in base.allocation.source_clauses}}
    scope = ConfiguredStrategicScope.model_validate(base.strategic_review_scope.model_dump() | {"source_clause":refs["6.3"]})
    fields = dict(policy_version=version, source_hashes={"policy":new.sha, "philosophy":ph_sha},
        inherited_content_approval_date=(base.inherited_content_approval_date
            if isinstance(base, ExternalSnapshot) else base.content_approved_on),
        allocation=allocation, rules=rules,
        contextual_clauses=refs, strategic_review_scope=scope, etf_listings=getattr(base, "etf_listings", {}), **bindings)
    short_scope = ShortDirection() if short_change else getattr(base, "short_direction", None)
    if short_scope is not None:
        if NOTICE.encode() not in policy:
            raise PolicyError("SHORT_SCOPE_MISSING")
        fields["short_direction"] = short_scope
    independent_scope=IndependentSpotStrategy() if independent_change else getattr(base,"independent_spot_strategy",None)
    if independent_scope is not None:
        fields["independent_spot_strategy"]=independent_scope
    earn_scope = StrategyEarn() if earn_change else getattr(base, "strategy_earn", None)
    if earn_scope is not None:
        if EARN_NOTICE.encode() not in policy:
            raise PolicyError("STRATEGY_EARN_SCOPE_MISSING")
        fields["strategy_earn"] = earn_scope
    if hasattr(base, "btc_governance"):
        from .btc_governance import SECTIONS
        snapshot = ExternalBtcSnapshot(**fields, btc_governance=base.btc_governance.model_dump() | {
            "source_clauses":{key:refs[key] for key in SECTIONS}})
    else:
        snapshot = ExternalSnapshot(**fields)
    changes = {"executable_thresholds":{key:{"before":pct(prior_rules[key].threshold), "after":pct(value)}
               for key,value in changed_rules.items()}, "descriptive_diff":{}}
    if earn_change:
        changes["strategy_earn"] = earn_scope.model_dump(mode="json")
    elif short_change:
        changes["short_direction"] = short_scope.model_dump(mode="json")
    elif independent_change:
        changes["independent_spot_strategy"]=independent_scope.model_dump(mode="json")
    elif manual_guidance:
        changes["manual_guidance"] = manual_guidance
    elif changed:
        changes["registered_asset_scope"] = {"before":base.allocation.denominator, "after":denominator,
            "source_sections":sorted(changed), "funding_and_execution_authority":"UNCHANGED"}
    for label, previous, revised in (("philosophy", content_only(previous_philosophy) if changed else previous_philosophy, philosophy),
        ("policy_notes", old.ref("11").text.encode() if "11" in old.sections else b"",
         new.ref("11").text.encode() if "11" in new.sections else b"")):
        if previous != revised:
            changes["descriptive_diff"][label] = list(difflib.unified_diff(
                previous.decode().splitlines(), revised.decode().splitlines(), lineterm=""))
    return snapshot, changes


def source_bindings(base):
    if isinstance(base, ConfiguredSnapshot):
        return dict(target_issuers=base.target_issuers, target_symbols=base.target_symbols,
                    listings={key:item.model_dump(mode="json") for key, item in base.listings.items()})
    config = from_snapshot(base)
    labels, symbols = {}, {}
    for label in base.allocation.direct_equity.keys() - {"unallocated"}:
        tickers, issuer = policy_target_identity(label)
        if issuer not in config.direct_issuer_targets:
            raise PolicyError("BASE_TARGET_IDENTITY_UNAVAILABLE")
        labels[label] = issuer
        symbols.update({symbol+":US":issuer for symbol in tickers})
    return dict(target_issuers=labels, target_symbols=symbols, listings={})



def make_bundle(store, db, scope, parent_id, sources, request_id, head, at, bindings):
    row = db.execute("SELECT * FROM policy_bundles WHERE scope=? AND bundle_id=?", (scope,parent_id)).fetchone()
    if row is None or row["version"] > head:
        raise PolicyError("INVALID_EXTERNAL_POLICY_PREDECESSOR")
    base = parse_snapshot(store._bundle(db, scope, parent_id)["snapshot"])
    ph, policy = sources
    snapshot, changes = derive_revision(base, bytes(row["philosophy"]), bytes(row["policy"]), ph, policy, head+1, bindings)
    bundle_id = "policy-" + digest(dict(scope=scope, request_id=request_id, version=head+1,
        predecessor=parent_id, source_hashes=snapshot.source_hashes, at=at))[:24]
    return dict(scope=scope, bundle_id=bundle_id, bundle_version=head+1, predecessor_version=head,
        source_hashes=snapshot.source_hashes, source_files={"philosophy":"philosophy.md", "policy":"policy.md"},
        snapshot=snapshot.model_dump(mode="json"), structured_sha256=digest(snapshot), created_at=at,
        content_approved_on=snapshot.content_approved_on, content_status=snapshot.content_status,
        deployment_status="NOT_DEPLOYED", effective_at=None, external_predecessor=parent_id, external_bindings=bindings), changes
