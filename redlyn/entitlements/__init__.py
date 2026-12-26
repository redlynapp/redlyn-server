"""Paid features: StoreKit verification, App Store notifications and admin grants.

Owns /api/entitlements, /api/admin/users (docs/API.md: Entitlements).
"""

from .router import router

__all__ = ["router"]
