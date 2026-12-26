"""OAuth 2.1 for the Claude connector: discovery, dynamic client registration, authorize, token.

Owns /oauth, /.well-known (docs/API.md: Claude connector).
"""

from .router import router

__all__ = ["router"]
