"""Cars and the garage (docs/API.md, "Cars and the garage"). Writes go through sync push; these
are reads and the actions that need the server: VIN decode, recall check, manual Q&A, the PDF."""

from __future__ import annotations

import threading
import time
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import StringConstraints
from sqlalchemy import select

from ..core.access import AiRoute, effective_access
from ..core.ai import (
    AiDep,
    AiFailed,
    AiRouteDep,
    AiUnavailable,
    Deadline,
    StopTools,
    still_yes,
)
from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.http import HttpDep
from ..core.ratelimit import Limit
from ..core.schema import ApiModel, Page
from ..models import ManualQuestion, Recall, ServiceRecord, Todo, new_id
from . import manual, manual_find, nhtsa, recalls, reminders, report, specs, work
from .common import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    car_or_404,
    local_today,
    page_list,
    page_query,
    user_zone,
)
from .schemas import (
    VIN_HELP,
    AskManual,
    CarOut,
    GarageStatus,
    ManualQuestionOut,
    RecallCheckOut,
    RecallOut,
    ReminderOut,
    ServiceRecordOut,
    TodoOut,
    VinOut,
    normalize_vin,
)
from .status import garage_status, live_cars

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["garage"])

# Each of these is a paid AI call; a phone stuck in a loop shouldn't run up the bill.
SPEC_FILLS = Limit("specs_fill", max_hits=20, window_seconds=3600)
QUESTIONS = Limit("manual_question", max_hits=60, window_seconds=3600)
MANUAL_FINDS = Limit("manual_find", max_hits=20, window_seconds=3600)
UNDERSTANDS = Limit("understand", max_hits=120, window_seconds=3600)

Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
CarFilter = Annotated[str | None, Query(alias="carId")]


# --- Cars ------------------------------------------------------------------------------------


@router.get("/api/cars", response_model=Page[CarOut])
def list_cars(
    user: CurrentUser,
    db: DbSession,
    include_sold: Annotated[bool, Query(alias="includeSold")] = False,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[CarOut]:
    cars, next_cursor = page_list(live_cars(db, user.id, include_sold=include_sold), cursor, limit)
    return Page[CarOut](items=[CarOut.of(c) for c in cars], next_cursor=next_cursor)


@router.get("/api/cars/{car_id}", response_model=CarOut)
def get_car(car_id: str, user: CurrentUser, db: DbSession) -> CarOut:
    return CarOut.of(car_or_404(db, user.id, car_id))


class VinIn(ApiModel):
    vin: Annotated[str, StringConstraints(max_length=40)]


@router.post("/api/garage/vin", response_model=VinOut)
def decode_vin_body(body: VinIn, user: CurrentUser, http: HttpDep) -> VinOut:
    """The same as GET /api/garage/vin/{vin}, with the VIN in the body: kept out of the address,
    so no access log (Redlyn's, nginx's, a proxy's) has it."""
    return decode_vin(body.vin, user, http)


@router.get("/api/garage/vin/{vin}", response_model=VinOut)
def decode_vin(vin: str, user: CurrentUser, http: HttpDep) -> VinOut:
    try:
        clean = normalize_vin(vin)
    except ValueError:
        raise ApiError(422, "invalid_request", f"vin: {VIN_HELP}") from None
    decoded = nhtsa.decode_vin(http, clean)
    return VinOut(
        vin=decoded.vin,
        year=decoded.year,
        make=decoded.make,
        model=decoded.model,
        trim=decoded.trim,
        fuel_type=decoded.fuel_type,
        body_class=decoded.body_class,
        engine=decoded.engine,
    )


@router.get("/api/garage/status", response_model=GarageStatus)
def get_garage_status(user: CurrentUser, db: DbSession) -> GarageStatus:
    return garage_status(db, user.id)


# --- Garage lists ----------------------------------------------------------------------------


@router.get("/api/service-records", response_model=Page[ServiceRecordOut])
def list_service_records(
    user: CurrentUser,
    db: DbSession,
    car_id: CarFilter = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[ServiceRecordOut]:
    stmt = select(ServiceRecord).where(
        ServiceRecord.user_id == user.id, ServiceRecord.deleted_at.is_(None)
    )
    if car_id is not None:
        stmt = stmt.where(ServiceRecord.car_id == car_id)
    stmt = stmt.order_by(
        ServiceRecord.performed_on.desc(), ServiceRecord.created_at.desc(), ServiceRecord.id
    )
    rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[ServiceRecordOut](
        items=[ServiceRecordOut.of(r) for r in rows], next_cursor=next_cursor
    )


@router.get("/api/reminders", response_model=Page[ReminderOut])
def list_reminders(
    user: CurrentUser,
    db: DbSession,
    car_id: CarFilter = None,
    due_within_days: Annotated[int | None, Query(alias="dueWithinDays", ge=0, le=3650)] = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[ReminderOut]:
    items = reminders.list_due(db, user.id, car_id=car_id, within_days=due_within_days)
    chunk, next_cursor = page_list(items, cursor, limit)
    return Page[ReminderOut](
        items=[ReminderOut.of(i.reminder) for i in chunk], next_cursor=next_cursor
    )


@router.get("/api/todos", response_model=Page[TodoOut])
def list_todos(
    user: CurrentUser,
    db: DbSession,
    car_id: CarFilter = None,
    done: bool | None = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[TodoOut]:
    stmt = select(Todo).where(Todo.user_id == user.id, Todo.deleted_at.is_(None))
    if car_id is not None:
        stmt = stmt.where(Todo.car_id == car_id)
    if done is not None:
        stmt = stmt.where(Todo.done.is_(done))
    stmt = stmt.order_by(Todo.position, Todo.created_at, Todo.id)
    rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[TodoOut](items=[TodoOut.of(r) for r in rows], next_cursor=next_cursor)


@router.get("/api/recalls", response_model=Page[RecallOut])
def list_recalls(
    user: CurrentUser,
    db: DbSession,
    car_id: CarFilter = None,
    unseen: bool | None = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[RecallOut]:
    stmt = select(Recall).where(Recall.user_id == user.id, Recall.deleted_at.is_(None))
    if car_id is not None:
        stmt = stmt.where(Recall.car_id == car_id)
    if unseen:
        stmt = stmt.where(
            Recall.seen_at.is_(None), Recall.fixed_on.is_(None), Recall.hidden_at.is_(None)
        )
    stmt = stmt.order_by(Recall.reported_on.desc(), Recall.created_at.desc(), Recall.id)
    rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[RecallOut](items=[RecallOut.of(r) for r in rows], next_cursor=next_cursor)


# --- Actions ---------------------------------------------------------------------------------


@router.post("/api/cars/{car_id}/recalls/check", response_model=RecallCheckOut)
def check_recalls(car_id: str, user: CurrentUser, db: DbSession, http: HttpDep) -> RecallCheckOut:
    car = car_or_404(db, user.id, car_id)
    result = recalls.check_car(db, http, car)
    db.commit()
    return RecallCheckOut(
        checked=True,
        found=result.found,
        new=result.new,
        recalls=[RecallOut.of(r) for r in result.recalls],
    )


@router.get("/api/cars/{car_id}/maintenance-report.pdf")
def maintenance_report(
    car_id: str,
    user: CurrentUser,
    db: DbSession,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> Response:
    car = car_or_404(db, user.id, car_id)
    data = report.gather(db, car, from_, to)
    pdf = report.render(data)
    name = report.file_name(car, data.today)
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{name}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post(
    "/api/cars/{car_id}/manual/questions", status_code=201, response_model=ManualQuestionOut
)
def ask_manual(
    car_id: str,
    body: AskManual,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    route: AiRouteDep,
    limiter: LimiterDep,
    http: HttpDep,
    request: Request,
) -> JSONResponse:
    car = car_or_404(db, user.id, car_id)
    question_id = body.id or new_id()
    # One request per question at a time: held before looking for a saved answer, so a retry
    # arriving as the first one finishes finds the answer, never a second paid one.
    key = (user.id, question_id)
    with _ANSWERING_LOCK:
        if key in _ANSWERING:
            raise ApiError(409, "still_answering", "Still answering that one. It'll show up soon.")
        _ANSWERING.add(key)
    try:
        db.expire_all()  # a row another request saved meanwhile
        existing = db.get(ManualQuestion, question_id)
        if existing is not None:
            if existing.user_id != user.id:
                raise ApiError(409, "conflict", "That id is already in use. Make a new one.")
            if existing.deleted_at is not None:
                raise ApiError(404, "not_found", "That question was deleted.")
            # A retry for the car as it is on the phone now: an answer saved for the car before
            # a correction there isn't handed back as this car's.
            if (
                body.car_identity is not None
                and existing.car_identity is not None
                and existing.car_identity != body.car_identity
            ):
                raise ApiError(409, "car_changed", CAR_CHANGED)
            # A retry: the answer from the first time, without asking (and paying) again.
            return JSONResponse(
                ManualQuestionOut.of(existing).model_dump(mode="json"), status_code=200
            )
        if not provider.enabled or not effective_access(db, user, settings).ai:
            raise AiUnavailable()
        # The phone asks about the car as it has it: one that's different here (a correction on
        # either side not synced yet) isn't asked about, or paid for.
        if body.car_identity is not None and specs.identity(car) != body.car_identity:
            raise ApiError(409, "car_changed", CAR_CHANGED)
        # A failed answer is paid for again only on a new tap of Retry (its own attempt id),
        # never by the same request, or the same tap's request, arriving twice.
        if _failed_lately(key, body.attempt):
            raise ApiError(
                409, "answer_failed", "That answer didn't come through. Tap Retry to ask again."
            )
        limiter.hit(QUESTIONS, user.id)
        try:
            row = manual.ask(
                db,
                provider,
                settings.files_dir,
                user,
                car,
                body.question,
                question_id=question_id,
                full=route.full,
                # Before each tool: still the AI and the yes it began with, read live.
                recheck=still_yes(request, db, user, route),
                http=http,
            )
        except ApiError as failure:
            # Paid for and not kept (a provider failure, the car or their settings changed
            # meanwhile): the same attempt sent again doesn't pay again.
            if isinstance(failure, AiFailed) or failure.code in SPENT_CODES:
                with _ANSWERING_LOCK:
                    _FAILED.setdefault(key, {})[body.attempt] = time.monotonic()
            raise
    finally:
        with _ANSWERING_LOCK:
            _ANSWERING.discard(key)
    return JSONResponse(ManualQuestionOut.of(row).model_dump(mode="json"), status_code=201)


_ANSWERING: set[tuple[str, str]] = set()
_ANSWERING_LOCK = threading.Lock()
# Questions whose answer failed lately, by (user, id): each failed attempt (None for the first
# ask) and when (time.monotonic). In memory: a restart forgets them.
_FAILED: dict[tuple[str, str], dict[str | None, float]] = {}
FAILED_KEPT = 15 * 60
SPENT_CODES = frozenset({"car_changed", "ai_settings_changed"})
CAR_CHANGED = "The car changed while this was asked. Ask again for the car as it is now."


def _failed_lately(key: tuple[str, str], attempt: str | None) -> bool:
    """Whether this attempt at this question already failed. The first ask (no attempt) also
    counts as failed once any attempt has: after a failure only a new Retry pays again."""
    now = time.monotonic()
    with _ANSWERING_LOCK:
        for old_key, attempts in list(_FAILED.items()):
            for old in [a for a, at in attempts.items() if now - at > FAILED_KEPT]:
                del attempts[old]
            if not attempts:
                del _FAILED[old_key]
        attempts = _FAILED.get(key, {})
        return attempt in attempts or (attempt is None and bool(attempts))


_FINDING: set[tuple[str, str]] = set()
_FINDING_LOCK = threading.Lock()


@router.get("/api/cars/{car_id}/manual/questions", response_model=Page[ManualQuestionOut])
def list_manual_questions(
    car_id: str,
    user: CurrentUser,
    db: DbSession,
    limit: Limit = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> Page[ManualQuestionOut]:
    car = car_or_404(db, user.id, car_id)
    stmt = (
        select(ManualQuestion)
        .where(
            ManualQuestion.user_id == user.id,
            ManualQuestion.car_id == car.id,
            ManualQuestion.deleted_at.is_(None),
        )
        .order_by(ManualQuestion.created_at.desc(), ManualQuestion.id.desc())
    )
    rows, next_cursor = page_query(db, stmt, cursor, limit)
    return Page[ManualQuestionOut](
        items=[ManualQuestionOut.of(r) for r in rows], next_cursor=next_cursor
    )


# --- Know my car -----------------------------------------------------------------------------


def _require_ai(
    db: DbSession, user: CurrentUser, settings: ConfigDep, provider: AiDep, route: AiRoute
) -> None:
    """AI on, and a yes to the line that names what these send, from the same read
    the provider was made from."""
    if not provider.enabled or not effective_access(db, user, settings).ai:
        raise AiUnavailable()
    if not route.full:
        raise ApiError(
            403,
            "ai_consent_needed",
            "This sends your car's records to AI, which needs your yes to the new line in "
            "Settings, then AI.",
        )


@router.post("/api/cars/{car_id}/specs/fill", response_model=CarOut)
def fill_specs(
    car_id: str,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    route: AiRouteDep,
    http: HttpDep,
    limiter: LimiterDep,
    request: Request,
) -> CarOut:
    """Quick specs from the person's AI (their manual first, then web search). Values they
    typed or confirmed stay. The car comes back with its new specs, also in the next pull."""
    car = car_or_404(db, user.id, car_id)
    _require_ai(db, user, settings, provider, route)
    limiter.hit(SPEC_FILLS, user.id)
    recheck = still_yes(request, db, user, route)
    return CarOut.of(specs.fill(db, provider, http, settings.files_dir, user, car, recheck=recheck))


class ManualLinkOut(ApiModel):
    url: str
    title: str
    host: str
    source: str  # known|search


class ManualFindOut(ApiModel):
    links: list[ManualLinkOut]
    searched: bool  # whether AI searched the maker's site (it needs AI on)


@router.post("/api/cars/{car_id}/manual/find", response_model=ManualFindOut)
def find_manual(
    car_id: str,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    route: AiRouteDep,
    limiter: LimiterDep,
    http: HttpDep,
    request: Request,
    search: bool = True,
) -> ManualFindOut:
    """Links to the car's owner's manual on its maker's own site: the known ones, then what the
    person's AI finds searching only that maker's domains (`search=false` skips the search).
    Nothing is downloaded or saved; the phone shows the PDF and asks "Is this your manual?"
    first. A failed or rate-limited search still gives the known links."""
    # The phone's wait starts now: NHTSA's lookup and the search share this one budget.
    clock = Deadline(manual_find.FIND_DEADLINE)
    car = car_or_404(db, user.id, car_id)
    known = manual_find.known_links(car)
    links: list[manual_find.ManualLink] = []
    searched = False
    ai_on = provider.enabled and route.full
    if search and ai_on and manual_find.maker(car.make) is not None:
        # One search per car at a time: a phone that gave up waiting and asks again doesn't
        # start (and pay for) a second one while the first still runs.
        key = (user.id, car.id)
        with _FINDING_LOCK:
            running = key in _FINDING
            _FINDING.add(key)
        if running:
            raise ApiError(
                409, "still_searching", "Still searching the maker's site. Try again in a minute."
            )
        try:
            limiter.hit(MANUAL_FINDS, user.id)
            found = manual_find.search(
                db, provider, http, user, car, clock=clock,
                may_send=still_yes(request, db, user, route),
            )  # fmt: skip
            # Only a search that ran counts: none could run without NHTSA's name for the car.
            links, searched = found or [], found is not None
        except StopTools as stop:
            raise manual.stopped(db, user, car, "manual_find", stop) from None
        except ApiError as failure:  # AiFailed is one; so is 429 rate_limited
            if not known or not (isinstance(failure, AiFailed) or failure.status == 429):
                raise
        finally:
            with _FINDING_LOCK:
                _FINDING.discard(key)
    # Known links first: they need no AI, and they're the maker's own pattern. A search's real
    # pages come after, for when a known link isn't the one.
    links = known + [link for link in links if all(link.url != k.url for k in known)]
    return ManualFindOut(
        links=[
            ManualLinkOut(url=link.url, title=link.title, host=link.host, source=link.source)
            for link in links
        ],
        searched=searched,
    )


class UnderstandIn(ApiModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    # The phone's own date, so "today" and "Monday" are the person's days.
    today: date | None = None


@router.post("/api/garage/understand", response_model=work.WorkDraft)
def understand_work(
    body: UnderstandIn,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    provider: AiDep,
    route: AiRouteDep,
    limiter: LimiterDep,
    request: Request,
) -> work.WorkDraft:
    """ "I just added 6 quarts of oil to my Malibu" as a draft service. Nothing is saved."""
    _require_ai(db, user, settings, provider, route)
    limiter.hit(UNDERSTANDS, user.id)
    recheck = still_yes(request, db, user, route)
    today = local_today(user_zone(db, user.id))
    if body.today is not None and abs((body.today - today).days) <= 1:
        today = body.today  # the phone's day, within the day either side of the server's
    return work.understand(db, provider, user, body.text, today, recheck=recheck)
