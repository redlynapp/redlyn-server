"""Every table in the Redlyn database. Import models from here.

The first schema is in the first migration (redlyn/migrations/versions/0001_initial.py),
so feature work shouldn't need schema changes. If one is truly needed, add a new migration:
    alembic revision --autogenerate -m "what changed"
"""

from .accounts import AppSettings, Device, Entitlement, IrsRate, User
from .assistants import AiChoice, Assistant, DrivePresence, LiveLocation, TrackingPause
from .base import Base, SyncedRecord, UtcDateTime, new_id
from .driving import Place, SortingBatch, SortingRule, Trip, TripPoint, WorkSchedule
from .fuel_scans import FuelScanBatch, FuelScanItem
from .garage import (
    Car,
    Document,
    FuelFillup,
    ManualQuestion,
    MonthClose,
    MonthCloseOdometer,
    Recall,
    Reminder,
    ServiceRecord,
    Todo,
)
from .importing import (
    ImportBatch,
    ImportHeldRow,
    ImportPlaceSpot,
    ImportRoute,
    ImportRouteRule,
    ImportTagAction,
    ImportTrip,
)
from .oauth import OAuthClient, OAuthCode, OAuthToken
from .ops import AiRequest, JobRun, ServerAiKey
from .push import LiveActivity, PushMessage
from .tesla import TeslaAccount, TeslaCall, TeslaReading, TeslaVehicle

__all__ = [
    "AiChoice",
    "AiRequest",
    "AppSettings",
    "Assistant",
    "Base",
    "Car",
    "Device",
    "Document",
    "DrivePresence",
    "TrackingPause",
    "Entitlement",
    "FuelFillup",
    "FuelScanBatch",
    "FuelScanItem",
    "IrsRate",
    "ImportBatch",
    "ImportHeldRow",
    "ImportPlaceSpot",
    "ImportRoute",
    "ImportRouteRule",
    "ImportTagAction",
    "ImportTrip",
    "JobRun",
    "LiveActivity",
    "LiveLocation",
    "ManualQuestion",
    "MonthClose",
    "MonthCloseOdometer",
    "OAuthClient",
    "OAuthCode",
    "OAuthToken",
    "Place",
    "PushMessage",
    "Recall",
    "Reminder",
    "ServerAiKey",
    "ServiceRecord",
    "SortingBatch",
    "SortingRule",
    "SyncedRecord",
    "TeslaAccount",
    "TeslaCall",
    "TeslaReading",
    "TeslaVehicle",
    "Todo",
    "Trip",
    "TripPoint",
    "User",
    "UtcDateTime",
    "WorkSchedule",
    "new_id",
]
