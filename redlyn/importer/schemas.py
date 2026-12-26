from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from ..core.ids import UuidStr
from ..core.schema import ApiModel


class TagCluster(ApiModel):
    tag: Literal["business", "commute", "personal"]
    purpose: str | None = Field(default=None, max_length=300)
    # Only these trips of the cluster (the rest were unticked in review). None: all of them.
    trip_ids: list[UuidStr] | None = Field(default=None, min_length=1, max_length=5000)


class UndoTag(ApiModel):
    undo_id: UuidStr


class ResolveHeld(ApiModel):
    action: Literal["add", "skip"]


class AttachSpot(ApiModel):
    """POST .../spots/{spotId}/place: the spot is this place. place_is_new says the phone just
    made the place for this spot, so Undo may delete it again (if it hasn't changed since)."""

    place_id: UuidStr
    place_is_new: bool = False


class ConfirmCard(ApiModel):
    """The commute card or the commute-stop card. trip_ids: the ticked trips (the rest go back to
    the routes, and [] sends them all back). None: all of them."""

    kind: Literal["commute", "stops"]
    trip_ids: list[UuidStr] | None = Field(default=None, max_length=5000)


class TagDrives(ApiModel):
    """A day, a store or a town: the ticked drives. None: every drive the preview offered."""

    trip_ids: list[UuidStr] | None = Field(default=None, max_length=5000)


class MarkTheRest(ApiModel):
    """The count the preview showed: if it changed, nothing is marked."""

    count: int = Field(ge=0)


class AssignCar(ApiModel):
    car_id: UuidStr
    from_date: date | None = Field(default=None, alias="from")
    to_date: date | None = Field(default=None, alias="to")
    trip_ids: list[UuidStr] | None = Field(default=None, min_length=1, max_length=1000)
    cluster_id: UuidStr | None = None

    @model_validator(mode="after")
    def selection(self):
        has_dates = self.from_date is not None or self.to_date is not None
        if sum((has_dates, self.trip_ids is not None, self.cluster_id is not None)) != 1:
            raise ValueError("Choose a date range, tripIds, or clusterId.")
        if has_dates and (self.from_date is None or self.to_date is None):
            raise ValueError("Supply both from and to.")
        if has_dates and not (1900 <= self.from_date.year <= self.to_date.year <= 2999):
            raise ValueError("Use dates between 1900 and 2999.")
        if has_dates and self.to_date < self.from_date:
            raise ValueError("to must be on or after from.")
        return self
