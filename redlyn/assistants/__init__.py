"""Named assistants: per-person keys, and coarse status sharing per assistant.

Owns /api/assistants, /api/assistant/status and /api/status/driving (docs/API.md, "Assistants").
"""

from .router import router

__all__ = ["router"]
