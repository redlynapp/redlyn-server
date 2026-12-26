"""The read-only Claude connector (Streamable HTTP MCP).

Owns /mcp (docs/API.md: Claude connector).
"""

from .router import router

__all__ = ["router"]
