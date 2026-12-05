"""Read and reconcile the wallet owner's original WeChat Pay XLSX export."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import re
from zipfile import ZipFile

from openpyxl import load_workbook

from backend.services.consumption.contracts import (
    FieldAvailability, NormalizedRawTransaction, ParsedStatement, StatementMetadata, source_file_hash,
)

HEADERS = ("交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)",
           "支付方式", "当前状态", "交易单号", "商户单号", "备注")
BEIJING = timezone(timedelta(hours=8))
DATE_TIME = "%Y-%m-%d %H:%M:%S"
INSTITUTION = "WECHAT"
WALLET = "WALLET"
MAX_BYTES = 10 * 1024 * 1024


def _text(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("WECHAT_EXPECTED_TEXT")
    return value.strip()


def _amount(value):
    text = str(value).strip().removeprefix("¥").removeprefix("￥")
    if not re.fullmatch(r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]{1,2})?", text):
        raise ValueError("WECHAT_INVALID_AMOUNT")
    return Decimal(text.replace(",", "")).quantize(Decimal("0.01"))


def _time(value):
    stamp = value if isinstance(value, datetime) else datetime.strptime(_text(value), DATE_TIME)
    if stamp.tzinfo is not None:
        raise ValueError("WECHAT_EXPECTED_BEIJING_LOCAL_TIME")
    return stamp.replace(tzinfo=BEIJING)


def funding(method):
    if method == "零钱":
        return WALLET
    if not method or method == "/":
        return "UNKNOWN"
    if any(marker in method for marker in ("+", "＋", "组合", "混合")):
        return "MIXED"
    if any(marker in method for marker in ("信用卡", "储蓄卡", "银行卡", "借记卡")):
        return "BANK"
    return "OTHER"


def _event(transaction_type, direction, method, status):
    if transaction_type in {"充值", "零钱充值", "提现", "零钱提现"}:
        return "INTERNAL_TRANSFER"
    if (direction == "收入" and transaction_type.endswith("退款")
            and status.startswith(("已退款", "已全额退款", "退款成功"))):
        return "REFUND" if method in {WALLET, "UNKNOWN"} else "EXCLUDED"
    if direction != "支出" or method != WALLET:
        return "EXCLUDED"
    if transaction_type == "商户消费" and status.startswith(("支付成功", "已退款", "已全额退款")):
        return "CONSUMPTION"
    return "OTHER" if status.startswith(("支付成功", "已转账", "对方已收钱", "已领取")) else "EXCLUDED"


def _summary_value(prefix, lines):
    matches = [match.groups() for line in lines if (match := re.fullmatch(
        rf"{prefix}[：:]\s*(\d+)\s*笔\s*([0-9,.]+)\s*元", line,
    ))]
    if len(matches) != 1:
        raise ValueError("WECHAT_SUMMARY_MISSING")
    count, amount = matches[0]
    return int(count), _amount(amount)


def parse_wechat_wallet_xlsx(source):
    if len(source) > MAX_BYTES or not source.startswith(b"PK\x03\x04"):
        raise ValueError("WECHAT_INVALID_XLSX")
    with ZipFile(BytesIO(source)) as archive:
        names = set(archive.namelist())
        if (sum(item.file_size for item in archive.infolist()) > 5 * MAX_BYTES
                or not {"[Content_Types].xml", "xl/workbook.xml"} <= names
                or "xl/vbaProject.bin" in names):
            raise ValueError("WECHAT_INVALID_WORKBOOK")
    workbook = load_workbook(BytesIO(source), read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) != 1:
            raise ValueError("WECHAT_EXPECTED_ONE_WORKSHEET")
        cells = workbook.worksheets[0].iter_rows()
        header = []
        for row in cells:
            values = tuple(cell.value for cell in row)
            if values[:len(HEADERS)] == HEADERS and not any(v is not None for v in values[len(HEADERS):]):
                break
            if len(header) >= 50 or any(v is not None for v in values[1:]):
                raise ValueError("WECHAT_HEADER_INVALID")
            header.append(_text(values[0]))
        else:
            raise ValueError("WECHAT_HEADER_MISSING")
        if "微信支付账单明细" not in header:
            raise ValueError("WECHAT_NOT_PAYMENT_EXPORT")
        owner, = [m[1] for line in header if (m := re.fullmatch(r"微信昵称[：:]\s*\[([^\]]+)\]", line))]
        start_text, end_text = next(
            m.groups() for line in header if (m := re.fullmatch(
                r"起始时间[：:]\s*\[([^\]]+)\]\s*终止时间[：:]\s*\[([^\]]+)\]", line,
            ))
        )
        start, end = _time(start_text), _time(end_text)
        exported, = [m[1] for line in header if (m := re.fullmatch(r"导出时间[：:]\s*\[?([^\]]+)\]?", line))]
        exported = _time(exported.strip())
        if start > end or end > exported:
            raise ValueError("WECHAT_RANGE_INVALID")
        # The export has a nickname rather than a stable provider account ID.
        # Admission pins this observed profile in private sync configuration.
        account = source_file_hash(owner.encode())
        rows = []
        identifiers = set()
        counts = Counter()
        amounts = Counter()
        for index, cells_row in enumerate(cells, start=len(header) + 2):
            values = tuple(cell.value for cell in cells_row)
            if all(value is None for value in values):
                continue
            if (len(values) < len(HEADERS) or any(v is not None for v in values[len(HEADERS):])
                    or any(cell.data_type == "f" for cell in cells_row)):
                raise ValueError("WECHAT_DETAIL_INVALID")
            when, kind, party, item, direction, amount_value, method, state, order, merchant, note = values[:11]
            when = _time(when)
            kind, party, item, direction, method, state, order, merchant, note = map(
                _text, (kind, party, item, direction, method, state, order, merchant, note),
            )
            if (not kind or not state or direction not in {"收入", "支出", "/"} or not start <= when <= end
                    or not re.fullmatch(r"[0-9]{16,64}", order) or order in identifiers
                    or len(merchant) > 128 or re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", merchant)):
                raise ValueError("WECHAT_DETAIL_INVALID")
            identifiers.add(order)
            magnitude = _amount(amount_value)
            counts[direction] += 1
            amounts[direction] += magnitude
            group = funding(method)
            signed = -magnitude if direction == "支出" else magnitude
            rows.append(NormalizedRawTransaction(
                source_row_index=index, source_row_identity=order, transaction_date=when.date(),
                transaction_date_availability=FieldAvailability.AVAILABLE,
                posting_date=None, posting_date_availability=FieldAvailability.SOURCE_UNAVAILABLE,
                amount=signed, currency="CNY", raw_description=" · ".join(v for v in (party, item) if v and v != "/") or kind,
                account_masked=account, instrument_masked=None, counterparty=party,
                parser_provenance={
                    "adapter": "wechat_wallet_xlsx", "transaction_time": when.isoformat(), "transaction_type": kind,
                    "product": item, "direction": direction, "payment_method": method, "funding": group,
                    "status": state, "merchant_order": merchant, "note": note,
                    "wechat_event": _event(kind, direction, group, state), "exported_at": exported.isoformat(),
                },
            ))
        detail_count, = [int(m[1]) for line in header if (m := re.fullmatch(r"共\s*(\d+)\s*笔记录", line))]
        if detail_count != len(rows) or any(
            _summary_value(label, header) != (counts[direction], amounts[direction])
            for direction, label in (("收入", "收入"), ("支出", "支出"), ("/", "中性交易"))
        ):
            raise ValueError("WECHAT_SUMMARY_MISMATCH")
        return ParsedStatement(StatementMetadata(
            institution=INSTITUTION, statement_type=WALLET, source_format="XLSX",
            parser_version="wechat-wallet-xlsx-v1", account_masked=account,
            statement_period_start=start.date(), statement_period_end=end.date(),
            source_file_hash=source_file_hash(source),
            field_availability={"statement_period": FieldAvailability.AVAILABLE},
        ), tuple(rows))
    finally:
        workbook.close()
