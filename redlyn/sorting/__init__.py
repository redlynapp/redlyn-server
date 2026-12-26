"""Sorting drives: rules first, AI for the unsure ones, learning from the user's answers.

Owns /api/sorting, /api/trips/{id}/sort (docs/API.md: Sorting). Registers the `sortingRule`
record type. The rules themselves are pure functions in engine.py and learning.py.
"""

from ..core.syncing import SyncType, register
from ..models import SortingRule
from .records import WIRE_NAMES, apply_sorting_rule_push, sorting_rule_to_json
from .router import router

register(
    SyncType(
        "sortingRule",
        SortingRule,
        sorting_rule_to_json,
        apply_sorting_rule_push,
        wire_names=WIRE_NAMES,
    )
)

__all__ = ["router"]
