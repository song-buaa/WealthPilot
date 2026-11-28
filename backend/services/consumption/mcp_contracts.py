"""Private consumption tool arguments, shared by the bridge and backend."""
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

RUN_ID = r"^[A-Za-z0-9_-]{12,80}$"


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(pattern=RUN_ID)
    confirmed: Literal[True]


class SpendingQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_month: str | None = Field(default=None, pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")
    end_month: str | None = Field(default=None, pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$")
    months: int = Field(default=12, ge=1, le=24)
    account_ids: list[str] = Field(default_factory=list, max_length=20)
    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def range_bounds(self):
        if bool(self.start_date) != bool(self.end_date):
            raise ValueError("A day range requires both dates")
        if self.start_date and (
            self.start_month or self.end_month or self.start_date > self.end_date
            or self.start_date.year < 2000 or self.end_date.year > 2099
        ):
            raise ValueError("Invalid or mixed range")
        return self


class DetailQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_date: date | None = None
    end_date: date | None = None
    primary_category: Literal["DAILY", "TRAVEL", "HOUSING"] | None = None
    secondary_category: str | None = Field(default=None, max_length=48)
    classification_status: Literal["CLASSIFIED", "NEEDS_REVIEW"] | None = None
    account_ids: list[str] = Field(default_factory=list, max_length=20)
    min_amount_cny: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    max_amount_cny: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=50000)
    view: Literal["spending", "candidates"] = "spending"

    @model_validator(mode="after")
    def boundaries(self):
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("Date bounds reversed")
        if self.end_date == date.max:
            raise ValueError("End date out of range")
        if self.min_amount_cny is not None and self.max_amount_cny is not None and self.min_amount_cny > self.max_amount_cny:
            raise ValueError("Amount bounds reversed")
        if self.view == "candidates" and (self.primary_category or self.secondary_category or self.classification_status):
            raise ValueError("Classification filters apply only to eligible spending")
        return self
