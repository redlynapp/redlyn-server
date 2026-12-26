"""Settings → AI: off, Redlyn's AI, or the person's own key, on their own yes.

Owns /api/ai/settings and /api/ai/key (docs/API.md, "AI choice").
"""

from .router import router

__all__ = ["router"]
