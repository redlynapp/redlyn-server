"""The connector's MCP server: read-only tools over one person's Redlyn data.

Each tool call arrives through redlyn/mcp/router.py, which has already checked the OAuth access
token and put its user's id on the request. A tool reads that id and nothing else decides whose
data it sees: every query filters by it.

(No `from __future__ import annotations` here: the MCP SDK reads the tools' signatures at runtime
to build their input schemas.)
"""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import Icon, ToolAnnotations
from pydantic import Field
from sqlalchemy.orm import Session, sessionmaker

from .. import __version__
from ..assistants import status as assistant_status_query
from ..models import Assistant
from . import queries
from .queries import DEFAULT_LIMIT, MAX_LIMIT, QueryError

# Request-scope key the transport sets after checking the bearer token.
USER_ID_KEY = "redlyn.connector_user_id"
# Set too when the caller came with a named assistant's own key instead of the connector sign-in.
ASSISTANT_ID_KEY = "redlyn.connector_assistant_id"

INSTRUCTIONS = """\
Redlyn is a mileage log and garage app. These tools read one person's Redlyn data; they can't \
add, change or delete anything (tagging drives and closing months happen in the Redlyn app).

- Every drive is tagged business, commute or personal, which map to IRS Schedule C Part IV \
lines 44a (business), 44b (commuting) and 44c (other, i.e. personal). A drive with no tag yet \
"needs an answer": it's counted as unanswered and is in no line until the person sorts it.
- Dates are calendar dates in the person's own time zone (each result gives the zone and today's \
date there); a drive counts on the day it started. Distances are miles; money is US dollars.
- The deduction prices each business drive at the IRS standard mileage rate in force on its \
date: the person's own rates for that tax year if they set any, otherwise the IRS rates built \
into Redlyn. The IRS can change the rate mid-year (it did on July 1, 2026), so each year's \
`periods` show the rate used for each part of it (rateSource "user" or "irs"). A year Redlyn \
has no rate for is listed in missingRates and counts as $0.
- To look at one car, get its carId from garage_status first; carId "unknown" means drives \
recorded without a car.
- Long lists come in pages: pass nextCursor back as cursor for the next page.
- assistant_status answers only for a named assistant calling with its own Redlyn key, and only \
while the person shares their status with it. It's coarse by default (at work, driving, home, \
elsewhere) and includes live precise location only when separately opted in for that assistant.
"""

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)

FromDate = Annotated[
    str, Field(description="First day, YYYY-MM-DD, in the person's time zone (inclusive).")
]
ToDate = Annotated[
    str, Field(description="Last day, YYYY-MM-DD, in the person's time zone (inclusive).")
]
CarId = Annotated[
    str | None,
    Field(
        description='Only this car (a carId from garage_status), or "unknown" for drives with '
        "no car. Leave out for every car."
    ),
]
Limit = Annotated[int, Field(ge=1, le=MAX_LIMIT, description=f"Page size, 1 to {MAX_LIMIT}.")]
Cursor = Annotated[
    str | None,
    Field(description="nextCursor from the previous page. Leave out for the first page."),
]


def build_server(make_session: sessionmaker[Session], public_url: str) -> MCPServer:
    # MCP 2025-11-25, Schema Reference: Implementation / Icon (also in 2026-07-28).
    # https://modelcontextprotocol.io/specification/2025-11-25/schema#implementation
    # SDK 2.3 negotiates initialize through 2025-11-25 (and supports 2026-07-28 discovery).
    # Older peers receive these harmless additive hints too; no new capability is required.
    # PUBLIC_URL is HTTPS on real installs; keep HTTP for the supported local dev server.
    base = public_url.rstrip("/")
    server: MCPServer = MCPServer(
        name="redlyn",
        title="Redlyn",
        description="Read-only access to your Redlyn drives, mileage totals and garage.",
        instructions=INSTRUCTIONS,
        website_url="https://redlyn.app",
        icons=[
            Icon(src=f"{base}/icon-512.png", mime_type="image/png", sizes=["512x512"]),
            Icon(src=f"{base}/favicon.svg", mime_type="image/svg+xml", sizes=["any"]),
        ],
        version=__version__,
        log_level="WARNING",
    )

    def run[T](ctx: Context, query: Callable[[Session, str], T]) -> T:
        user_id = _user_id(ctx)
        if _assistant_id(ctx) is not None:
            raise ToolError(
                "This key only reads status. Drives and totals need the connector's own sign-in."
            )
        with make_session() as db:
            try:
                return query(db, user_id)
            except QueryError as error:
                raise ToolError(str(error)) from None

    @server.tool(title="Drives by date", annotations=_READ_ONLY)
    def list_trips(
        ctx: Context,
        from_date: FromDate,
        to_date: ToDate,
        tag: Annotated[
            Literal["business", "commute", "personal"] | None,
            Field(description="Only drives with this tag."),
        ] = None,
        status: Annotated[
            Literal["needs_answer", "sorted"] | None,
            Field(description="needs_answer: not tagged yet. sorted: tagged."),
        ] = None,
        car_id: CarId = None,
        limit: Limit = DEFAULT_LIMIT,
        cursor: Cursor = None,
    ) -> dict[str, Any]:
        """List the person's drives between two dates (inclusive), newest first.

        Each drive has its local date and start and end times, where it started and ended (a
        saved place's name, or the address), miles, the tag (business, commute or personal, or
        null while it needs an answer) with its Schedule C line (44a, 44b or 44c), who tagged
        it (rule, ai or user) and why, the business purpose, notes and the car. Filter by tag,
        status or car. For totals, use mileage_totals instead of adding these up.
        """
        return run(
            ctx,
            lambda db, user_id: queries.list_trips(
                db,
                user_id,
                from_date=from_date,
                to_date=to_date,
                tag=tag,
                status=status,
                car_id=car_id,
                limit=limit,
                cursor=cursor,
            ),
        )

    @server.tool(title="Mileage totals", annotations=_READ_ONLY)
    def mileage_totals(
        ctx: Context, from_date: FromDate, to_date: ToDate, car_id: CarId = None
    ) -> dict[str, Any]:
        """Add up miles between two dates (inclusive) by category and by car.

        Gives business miles (Schedule C line 44a), commute (44b), personal (44c) and
        unanswered (not tagged yet, in no line), the number of drives, totals for each car,
        and the standard mileage deduction, each drive at the IRS rate in force on its date
        (split into periods when the rate changed mid-year, as on July 1, 2026). Use it for
        questions like "how many business miles this quarter?" or "what's my mileage deduction
        so far this year?".
        """
        return run(
            ctx,
            lambda db, user_id: queries.totals(
                db, user_id, from_date=from_date, to_date=to_date, car_id=car_id
            ),
        )

    @server.tool(title="Drives that need an answer", annotations=_READ_ONLY)
    def unanswered_drives(
        ctx: Context, limit: Limit = DEFAULT_LIMIT, cursor: Cursor = None
    ) -> dict[str, Any]:
        """List the drives Redlyn couldn't sort on its own and is waiting for the person to tag
        as business, commute or personal, newest first.

        Includes how many there are and their total miles, and for each drive Redlyn's best
        guess and confidence when it has one. The person answers in the Redlyn app; these tools
        can't tag drives.
        """
        return run(
            ctx, lambda db, user_id: queries.unanswered(db, user_id, limit=limit, cursor=cursor)
        )

    @server.tool(title="Cars and garage status", annotations=_READ_ONLY)
    def garage_status(
        ctx: Context,
        include_sold: Annotated[
            bool, Field(description="Also list cars the person has sold.")
        ] = False,
    ) -> dict[str, Any]:
        """Show the person's cars and how each one is doing.

        For each car: year, make, model, trim, plate, VIN and fuel type; the estimated
        odometer; the next service reminders; registration, insurance and smog documents
        expiring within 60 days; open safety recalls; open to-dos; fuel economy (last and
        average MPG) and fuel cost per mile; and the last service. Car ids from here filter
        the other tools.
        """
        return run(ctx, lambda db, user_id: queries.garage(db, user_id, include_sold=include_sold))

    @server.tool(title="Upcoming reminders and expiries", annotations=_READ_ONLY)
    def upcoming_reminders(
        ctx: Context,
        within_days: Annotated[
            int, Field(ge=0, le=730, description="How many days ahead to look.")
        ] = 60,
        within_miles: Annotated[
            float,
            Field(
                ge=0,
                le=100_000,
                description="How many miles ahead to look, for reminders due by odometer.",
            ),
        ] = 500,
        car_id: Annotated[
            str | None,
            Field(description="Only this car (a carId from garage_status). Leave out for all."),
        ] = None,
    ) -> dict[str, Any]:
        """List what's coming due across the person's cars: service reminders due by date
        within within_days or by odometer within within_miles, and registration, insurance and
        smog documents expiring within within_days. Overdue and expired items come first.
        """
        return run(
            ctx,
            lambda db, user_id: queries.upcoming(
                db, user_id, within_days=within_days, within_miles=within_miles, car_id=car_id
            ),
        )

    @server.tool(title="Month or year report", annotations=_READ_ONLY)
    def period_report(
        ctx: Context,
        period: Annotated[
            str,
            Field(description='A month like "2026-10" or a year like "2026".'),
        ],
    ) -> dict[str, Any]:
        """The report for one calendar month or one year, in the person's time zone.

        Gives totals by category with Schedule C lines 44a, 44b and 44c, totals per car, a
        week-by-week (for a month) or month-by-month (for a year) breakdown, and the mileage
        deduction. For a month, also whether it has been closed and the odometer readings saved
        at the close. For a year, also the Schedule C figures per vehicle (with each car's
        placed-in-service date) and the year-end check: unanswered drives, months not closed,
        and whether the IRS rate is set. A period still in progress is reported up to today.
        """
        return run(ctx, lambda db, user_id: queries.report(db, user_id, period=period))

    @server.tool(title="Where the person is, roughly", annotations=_READ_ONLY)
    def assistant_status(ctx: Context) -> dict[str, Any]:
        """The person's status, if they share it with this assistant.

        Returns shared: true with coarse status (at_work, driving, home, elsewhere, or unknown when
        Redlyn hasn't seen a drive yet), asOf (rounded to 15 minutes) and stale (nothing new for a
        day, so it may be out of date). Returns shared: false, with no status, when they don't
        share it right now, for any reason. By default it never gives coordinates, an address, or a
        place's name; only when the person separately opts this assistant into precise location does
        the reply also include a live `precise` object (or null if unavailable/paused), with zero
        location history. Needs a named assistant's own Redlyn key as the bearer token.
        """
        _user_id(ctx)
        assistant_id = _assistant_id(ctx)
        if assistant_id is None:
            raise ToolError(
                "Status is shared per named assistant. Call this with that assistant's own key "
                "(Settings, then Connections, in the Redlyn app)."
            )
        with make_session() as db:
            row = db.get(Assistant, assistant_id)
            if row is None:
                raise ToolError("That assistant was removed.")
            return assistant_status_query.read(db, row)

    return server


def _assistant_id(ctx: Context) -> str | None:
    scope = getattr(ctx.request_context.request, "scope", None)
    value = scope.get(ASSISTANT_ID_KEY) if isinstance(scope, dict) else None
    return value if isinstance(value, str) and value else None


def _user_id(ctx: Context) -> str:
    request = ctx.request_context.request
    scope = getattr(request, "scope", None)
    user_id = scope.get(USER_ID_KEY) if isinstance(scope, dict) else None
    if not isinstance(user_id, str) or not user_id:
        # The transport refuses unauthenticated requests before they get here; this is a
        # second lock on the same door.
        raise ToolError("Not signed in to Redlyn.")
    return user_id
