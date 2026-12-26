"""Every router the app serves. Each feature package exposes one `router`; add nothing else here."""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    ai_settings,
    assistants,
    auth,
    branding,
    documents,
    emailer,
    entitlements,
    fuel,
    garage,
    health,
    importer,
    jobs,
    mcp,
    oauth,
    places,
    push,
    reports,
    settings,
    sorting,
    tesla,
    trips,
)

ROUTERS: list[APIRouter] = [
    branding.router,
    health.router,
    auth.router,
    push.router,
    trips.router,
    importer.router,
    importer.trip_routes,
    places.router,
    sorting.router,
    reports.router,
    garage.router,
    fuel.router,
    documents.router,
    settings.router,
    ai_settings.router,
    assistants.router,
    entitlements.router,
    jobs.router,
    emailer.router,
    oauth.router,
    mcp.router,
    tesla.router,
]
