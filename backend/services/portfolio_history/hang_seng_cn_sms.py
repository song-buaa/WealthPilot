"""Literal, owner-approved templates for the dedicated Hang Seng SMS ingress."""
from datetime import datetime
from decimal import Decimal
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.services.manual_wealth import BJT
from .hang_seng_cn import Binding, SMSFact

_FIELDS = {
    "suffix": r"[0-9]{4}",
    "occurred": r"[0-9年月日:\-/ ]{10,22}",
    "amount": r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})\.[0-9]{2}",
    "balance": r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})\.[0-9]{2}",
}
_TIME_FORMATS = {
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M",
    "%Y年%m月%d日 %H:%M:%S", "%Y年%m月%d日 %H:%M",
}


class Template(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    literal: str = Field(min_length=24, max_length=800)
    time_format: str
    direction: Literal["IN", "OUT"]
    binding: Binding

    @model_validator(mode="after")
    def check(self):
        if self.time_format not in _TIME_FORMATS:
            raise ValueError("unsupported bank time format")
        fields = re.findall(r"\{([a-z]+)\}", self.literal)
        if sorted(fields) != sorted(_FIELDS):
            raise ValueError("missing or duplicate bank fact fields")
        if not any(mark in self.literal for mark in ("恒生", "恆生", "Hang Seng")):
            raise ValueError("bank marker required")
        return self

    def pattern(self):
        pieces = re.split(r"\{([a-z]+)\}", self.literal)
        return re.compile("".join(
            rf"(?P<{piece}>{_FIELDS[piece]})" if i % 2 else re.escape(piece)
            for i, piece in enumerate(pieces)))


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    token_file: str = Field(min_length=1, max_length=1024)
    templates: list[Template] = Field(min_length=1, max_length=12)


def parse_sms(message, templates):
    """Reject unknown templates or ambiguous matches before opening the DB."""
    normalized = message.strip()
    candidates = []
    for template in templates:
        match = template.pattern().fullmatch(normalized)
        if not match:
            continue
        try:
            when = datetime.strptime(match["occurred"], template.time_format).replace(tzinfo=BJT)
            amount = Decimal(match["amount"].replace(",", ""))
            if template.direction == "OUT":
                amount = -amount
            fact = SMSFact(account_suffix=match["suffix"], event_at=when, amount=amount,
                           balance_after=Decimal(match["balance"].replace(",", "")),
                           currency=template.binding.currency)
        except ValueError:
            raise ValueError("HANG_SENG_SMS_FIELDS_UNVERIFIED") from None
        candidates.append((template.binding, fact))
    if len(candidates) != 1:
        raise ValueError("HANG_SENG_SMS_TEMPLATE_UNVERIFIED")
    return candidates[0]
