"""Uploaded photos and PDFs.

Owns /api/documents (docs/API.md: Documents); registers the `document` sync type.
"""

from ..core import syncing
from .router import router
from .sync import SYNC_TYPES

for _sync_type in SYNC_TYPES:
    syncing.register(_sync_type)

__all__ = ["router"]
