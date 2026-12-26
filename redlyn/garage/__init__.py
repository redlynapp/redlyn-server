"""Cars and the garage: service, reminders, to-dos, recalls, manual Q&A, maintenance report.

Owns /api/cars, /api/garage, /api/service-records, /api/reminders, /api/todos, /api/recalls
(docs/API.md: Cars and the garage); registers the car, serviceRecord, reminder, todo, recall and
manualQuestion sync types.

For other packages:
- status.garage_status(db, user_id): the Cars tab summary (the connector reuses it).
- reminders.recompute_all(db, user_id): the daily `reminders` job.
- recalls.check_all(db, http, user_id): the weekly `recall_check` job.
"""

from ..core import syncing
from .router import router
from .sync import SYNC_TYPES

for _sync_type in SYNC_TYPES:
    syncing.register(_sync_type)

__all__ = ["router"]
