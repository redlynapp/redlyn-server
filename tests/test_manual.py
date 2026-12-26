"""Owner's manual Q&A: Claude (faked) answers for one exact car, from its manual if uploaded."""

from __future__ import annotations

import json

import pytest
from garage_kit import account, blank_pdf, created, pdf_bytes, push_one, uid, upload
from helpers import bearer

from redlyn.core.claude import SMART_MODEL
from redlyn.garage import manual
from redlyn.models import AiRequest, Car, ManualQuestion

PAGES = [
    "Contents\nTires ...... 2\nCharging ...... 3",
    "Tire care\nThe recommended cold tire pressure is 42 psi front and rear.\nCheck monthly.",
    "Charging\nPlug in overnight. The charge port light turns green when charging.",
]


def answer(**overrides):
    body = {
        "answer": "42 psi front and rear, cold.",
        "from_manual": True,
        "sources": [{"page": 2, "quote": "The recommended cold tire pressure is 42 psi"}],
        "safety_related": True,
    }
    body.update(overrides)
    return body


@pytest.fixture
def alex(make_client, fake_http):
    fake_http.vpic_models("tesla", 2023, "Model 3", "Model S", "Model X", "Model Y")
    client = make_client(ANTHROPIC_API_KEY="test-key")
    token, user_id = account(client)
    car = created(
        client,
        token,
        "car",
        name="Sam's car",
        year=2023,
        make="TESLA",
        model="Model Y",
        trim="Long Range",
    )
    return client, token, user_id, car


def ask(client, token, car_id, question="What's the tire pressure?", **extra):
    return client.post(
        f"/api/cars/{car_id}/manual/questions",
        json={"question": question, **extra},
        headers=bearer(token),
    )


def test_without_a_manual_it_says_so_up_front(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.reply(answer(from_manual=False, sources=[], safety_related=False))

    response = ask(client, token, car["id"])

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["answer"].startswith(
        "There's no owner's manual uploaded for this car, so this answer is from general "
        "knowledge about the 2023 TESLA Model Y Long Range"
    )
    assert "42 psi" in body["answer"]
    assert manual.SAFETY_NOTE not in body["answer"]
    assert (body["model"], body["manualDocumentId"], body["sources"]) == (SMART_MODEL, None, [])
    (call,) = fake_claude.calls
    assert call.model == SMART_MODEL
    assert "2023 TESLA Model Y Long Range" in call.system
    assert "<manual>" not in call.system and "<manual>" not in call.text
    assert call.text == "What's the tire pressure?"


def test_safety_questions_get_the_note(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.reply(answer(from_manual=False, sources=[]))
    body = ask(client, token, car["id"]).json()
    assert body["answer"].endswith(manual.SAFETY_NOTE)


def test_with_a_manual_it_reads_the_pages_and_checks_quotes(alex, fake_claude):
    client, token, _, car = alex
    doc = upload(
        client, token, pdf_bytes(PAGES), kind="manual", carId=car["id"], title="Model Y manual"
    ).json()
    fake_claude.reply(
        answer(
            sources=[
                {"page": 2, "quote": "The recommended cold tire pressure is 42 psi"},
                {"page": 3, "quote": "Check monthly."},  # real quote, wrong page: fixed
                {"page": 2, "quote": "Rotate every 6,250 miles"},  # not in the manual: dropped
                {"page": 99, "quote": "nope"},
            ]
        )
    )

    body = ask(client, token, car["id"]).json()

    assert body["manualDocumentId"] == doc["id"]
    assert body["sources"] == [
        {"page": 2, "quote": "The recommended cold tire pressure is 42 psi"},
        {"page": 2, "quote": "Check monthly."},
    ]
    assert body["answer"].startswith("42 psi")
    assert body["answer"].endswith(manual.SAFETY_NOTE)
    (call,) = fake_claude.calls
    # The manual is material to read, in the question, never in the instructions.
    assert "<manual>" not in call.system
    assert "[Page 2]" in call.text and "42 psi front and rear" in call.text
    assert "The owner's manual (Model Y manual)" in call.text
    assert call.blocks[0]["cache_control"] == {"type": "ephemeral"}  # cached for follow-ups
    assert call.blocks[-1]["text"] == "What's the tire pressure?"


def test_manual_that_doesnt_cover_it(alex, fake_claude):
    client, token, _, car = alex
    upload(client, token, pdf_bytes(PAGES), kind="manual", carId=car["id"])
    fake_claude.reply(answer(from_manual=False, safety_related=False))
    body = ask(client, token, car["id"], "How much is it worth?").json()
    assert body["answer"].startswith("Your uploaded manual doesn't seem to cover this")
    assert body["sources"] == []


def test_another_cars_manual_isnt_used(alex, fake_claude):
    client, token, _, car = alex
    other = created(client, token, "car", name="Civic")
    upload(client, token, pdf_bytes(PAGES), kind="manual", carId=other["id"])
    fake_claude.reply(answer(from_manual=False, sources=[]))
    body = ask(client, token, car["id"]).json()
    assert body["manualDocumentId"] is None
    assert "<manual>" not in fake_claude.calls[0].text


def test_a_scanned_manual_goes_as_the_pdf(alex, fake_claude):
    client, token, _, car = alex
    upload(client, token, blank_pdf(3), kind="manual", carId=car["id"])
    fake_claude.reply(answer(sources=[{"page": 2, "quote": "anything"}, {"page": 7, "quote": "x"}]))

    body = ask(client, token, car["id"]).json()

    (call,) = fake_claude.calls
    assert call.block_types == ["document", "text"]
    # Nothing in a scanned PDF to check a quote against: not "from your manual", and it says
    # which page to look at (page 7 doesn't exist).
    assert body["sources"] == []
    assert body["manualDocumentId"] is None
    assert body["answer"].startswith(
        "Your manual is a scanned PDF, which Redlyn can't check, so this is AI's reading of it: "
        "look at your manual (page 2) before you rely on it."
    )


def test_a_big_scanned_manual_falls_back_and_says_so(alex, fake_claude, monkeypatch):
    client, token, _, car = alex
    monkeypatch.setattr(manual, "MAX_SCANNED_PDF_PAGES", 2)
    upload(client, token, blank_pdf(3), kind="manual", carId=car["id"])
    fake_claude.reply(answer(from_manual=False, sources=[], safety_related=False))
    body = ask(client, token, car["id"]).json()
    assert body["answer"].startswith("Redlyn couldn't read the text of your uploaded manual")
    assert body["manualDocumentId"] is None
    assert fake_claude.calls[0].block_types == ["text"]


def test_long_manuals_send_the_best_pages(alex, fake_claude, monkeypatch):
    client, token, _, car = alex
    filler = [f"Page about the infotainment system, section {i}. " * 5 for i in range(30)]
    pages = [PAGES[0], *filler[:15], PAGES[1], *filler[15:], PAGES[2]]
    upload(client, token, pdf_bytes(pages), kind="manual", carId=car["id"])
    monkeypatch.setattr(manual, "MAX_MANUAL_CHARS", 1200)
    fake_claude.reply(answer(sources=[{"page": 17, "quote": "cold tire pressure is 42 psi"}]))

    body = ask(client, token, car["id"], "What tire pressure should I use?").json()

    sent = fake_claude.calls[0].text
    assert "Only the pages that best match the question are included." in sent
    assert "[Page 17]" in sent and "42 psi" in sent
    assert "[Page 1]" in sent  # the contents page comes along
    assert "cache_control" not in fake_claude.calls[0].blocks[0]
    assert body["sources"] == [{"page": 17, "quote": "cold tire pressure is 42 psi"}]


def test_pick_pages_keeps_order_and_budget():
    pages = ("contents", "brakes brake fluid", "radio", "brake pads brake", "tires")
    chosen = manual.pick_pages(pages, "How do I check the brake fluid?", budget=80)
    assert chosen == [1, 3]  # the matches win the budget over the contents page
    roomy = manual.pick_pages(pages, "How do I check the brake fluid?", budget=1000)
    assert roomy == [0, 1, 3]  # contents comes along; radio and tires match nothing
    assert manual.pick_pages(pages, "zzz", budget=1000) == [0, 1]
    assert manual.pick_pages((), "anything", 100) == []


def test_ai_off_is_403_and_nothing_is_asked(client, fake_claude):
    token, _ = account(client)
    car = created(client, token, "car", name="Civic")
    response = ask(client, token, car["id"])
    assert response.status_code == 403
    assert response.json()["error"] == "ai_unavailable"
    assert fake_claude.calls == []


def test_claude_failure_is_502_and_logged(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.fail(529)
    response = ask(client, token, car["id"])
    assert response.status_code == 502
    assert response.json()["error"] == "ai_failed"
    with client.app.state.sessionmaker() as db:
        (logged,) = db.query(AiRequest).all()
        assert (logged.purpose, logged.ok, logged.subject_id) == ("manual", False, car["id"])
    assert (
        client.get(f"/api/cars/{car['id']}/manual/questions", headers=bearer(token)).json()["items"]
        == []
    )


def test_a_slow_answer_isnt_tried_again_by_the_server(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.timeout()
    assert ask(client, token, car["id"]).status_code == 502
    # One attempt inside the answer's deadline; the phone retries with the same id.
    assert len(fake_claude.calls) == 1


def test_retry_with_the_same_id_answers_from_the_first_time(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.reply(answer(from_manual=False, sources=[]))
    question_id = uid()
    first = ask(client, token, car["id"], id=question_id)
    again = ask(client, token, car["id"], id=question_id)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert len(fake_claude.calls) == 1


def test_questions_list_newest_first_and_deletes_by_push(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.answer_with(lambda call: answer(answer=call.text, from_manual=False, sources=[]))
    ids = [ask(client, token, car["id"], f"Question {n}?").json()["id"] for n in range(3)]

    listed = client.get(f"/api/cars/{car['id']}/manual/questions", headers=bearer(token)).json()
    assert {q["id"] for q in listed["items"]} == set(ids)
    assert listed["items"][0]["question"] in {"Question 0?", "Question 1?", "Question 2?"}

    assert push_one(client, token, "manualQuestion", ids[0], deleted=True)["status"] == "deleted"
    left = client.get(f"/api/cars/{car['id']}/manual/questions", headers=bearer(token)).json()
    assert ids[0] not in {q["id"] for q in left["items"]}


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"question": "   "},
        {"question": "x" * 2001},
        {"question": "ok", "id": "x"},
    ],
)
def test_bad_questions(alex, fake_claude, body):
    client, token, _, car = alex
    response = client.post(
        f"/api/cars/{car['id']}/manual/questions", json=body, headers=bearer(token)
    )
    assert response.status_code == 422
    assert fake_claude.calls == []


def test_other_users_cars_are_404(make_client, fake_claude):
    client = make_client(ANTHROPIC_API_KEY="test-key", SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    car = created(client, alex_token, "car", name="Model Y")
    assert ask(client, sam_token, car["id"]).status_code == 404
    listed = client.get(f"/api/cars/{car['id']}/manual/questions", headers=bearer(sam_token))
    assert listed.status_code == 404
    assert fake_claude.calls == []


@pytest.mark.parametrize(
    ("quote", "pages", "kept"),
    [
        ("42 PSI front and rear", ("x", "pressure is 42 psi front and rear."), [2]),
        ("“Check monthly…”", ("Check monthly. Then", "x"), [1]),
        ("", ("a",), []),
    ],
)
def test_check_sources_normalizes_quotes(quote, pages, kept):
    cites = [manual.ManualCite(page=2, quote=quote)]
    assert [s["page"] for s in manual.check_sources(cites, pages, None)] == kept


# --- The car assistant: lookups and the web ----------------------------------------------------


def test_it_can_look_up_the_cars_records(alex, fake_claude):
    client, token, _, car = alex
    created(
        client, token, "serviceRecord", carId=car["id"], performedOn="2026-11-16",
        title="Oil top-off", quantity=1, unit="qt", product="5W-30",
    )  # fmt: skip
    created(client, token, "todo", carId=car["id"], title="Oil Change")
    fake_claude.use_tools(("service_log", {}), ("reminders_and_todos", {}), ("car_profile", {}))
    fake_claude.answer_tool(answer(from_manual=False, sources=[], safety_related=False))

    body = ask(client, token, car["id"], "When did I last add oil?").json()

    first, second = fake_claude.calls
    names = {t["name"] for t in first.body["tools"]}
    assert names == {
        "car_profile", "service_log", "fuel_log", "reminders_and_todos", "recalls", "answer",
        "web_lookup",
    }  # fmt: skip
    # No web search alongside the owner's records: that's web_lookup's own, separate call.
    log, todos, profile = (r["content"] for r in second.body["messages"][-1]["content"])
    assert '"quantity":1.0' in log and '"product":"5W-30"' in log
    assert "Oil Change" in todos
    assert '"model":"Model Y"' in profile and '"vin"' not in profile
    assert body["answer"].startswith(
        "There's no owner's manual uploaded for this car, so this answer is from general "
        "knowledge about the 2023 TESLA Model Y Long Range, your records in Redlyn, not from "
        "your manual."
    )


def test_web_lookups_never_see_the_records_and_their_pages_are_checked(alex, fake_claude):
    client, token, _, car = alex
    push_one(client, token, "car", car["id"], vin="7SAYGDEE1PF000000", plate="9RDL123")
    real = "https://www.tesla.com/ownersmanual/2020_2024_modely/en_us/GUID-tires.html"
    fake_claude.use_tools(("web_lookup", {"topic": "tire_pressure"}))
    fake_claude.answer_tool(
        {"summary": "42 psi cold, front and rear.", "pages": [{"url": real, "title": "Tires"}]},
        searches={"model y tire pressure": [(real, "Tire Care and Maintenance")]},
    )
    fake_claude.answer_tool(
        answer(
            from_manual=False,
            sources=[],
            web_sources=[
                {"url": real, "title": "Tire care"},
                {"url": "https://made-up.example/page", "title": "Never searched"},
            ],
        )
    )

    body = ask(client, token, car["id"]).json()

    outer, lookup, final = fake_claude.calls
    assert "web_search" not in {t["name"] for t in outer.body["tools"]}
    (tool,) = [t for t in outer.body["tools"] if t["name"] == "web_lookup"]
    assert tool["input_schema"]["properties"]["topic"]["enum"] == list(manual.LOOKUP_TOPICS)
    assert lookup.text == "Vehicle: 2023 Tesla Model Y. Topic: recommended tire pressure"
    assert "7SAYGDEE1PF000000" not in str(lookup.body) and "9RDL123" not in str(lookup.body)
    (search,) = [t for t in lookup.body["tools"] if t["name"] == "web_search"]
    assert search["max_uses"] == manual.MAX_SEARCHES
    found = final.body["messages"][-1]["content"][0]["content"]
    assert found.startswith("42 psi cold") and real in found
    assert body["sources"] == [
        {"page": None, "quote": "Tire Care and Maintenance", "url": real,
         "title": "Tire Care and Maintenance"},
    ]  # fmt: skip
    assert ", the web, not from your manual." in body["answer"]
    assert body["answer"].endswith(manual.SAFETY_NOTE)
    with client.app.state.sessionmaker() as db:
        assert db.query(AiRequest).count() == 2  # the answer, and the lookup on its own


def test_a_lookup_takes_only_a_listed_topic(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.use_tools(("web_lookup", {"topic": "parts for 4567 Main St"}))
    fake_claude.answer_tool(answer(from_manual=False, sources=[]))
    ask(client, token, car["id"])
    assert len(fake_claude.calls) == 2, "no lookup ran"
    said = fake_claude.calls[1].body["messages"][-1]["content"][0]["content"]
    assert said.startswith("That isn't one of the topics")


def test_lookups_are_capped_per_answer(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.use_tools(("web_lookup", {"topic": "oil_capacity"}))
    fake_claude.answer_tool({"summary": "6 qt.", "pages": []})
    fake_claude.use_tools(("web_lookup", {"topic": "oil_filter"}))
    fake_claude.answer_tool({"summary": "PF63E.", "pages": []})
    fake_claude.use_tools(("web_lookup", {"topic": "wiper_sizes"}))
    fake_claude.answer_tool(answer(from_manual=False, sources=[]))
    ask(client, token, car["id"])
    assert len(fake_claude.calls) == 6  # 4 answer rounds, 2 lookups; the third was turned down
    third = fake_claude.calls[-1].body["messages"][-1]["content"][0]["content"]
    assert third.startswith("No more web lookups")


def test_a_manual_that_isnt_quoted_isnt_the_source(alex, fake_claude):
    client, token, _, car = alex
    upload(client, token, pdf_bytes(PAGES), kind="manual", carId=car["id"])
    fake_claude.reply(answer(sources=[{"page": 2, "quote": "nowhere in the manual"}]))
    body = ask(client, token, car["id"]).json()
    assert body["manualDocumentId"] is None, "the phone would say From your owner's manual"
    assert body["answer"].startswith("Your uploaded manual doesn't seem to cover this")


def test_a_car_deleted_while_ai_answers_stays_deleted(alex, fake_claude):
    client, token, _, car = alex

    def answer_after_a_delete(call, request):
        push_one(client, token, "car", car["id"], deleted=True)
        return fake_claude._message(
            call.model,
            [{"type": "text", "text": json.dumps(answer(from_manual=False, sources=[]))}],
        )

    fake_claude._queue.append(answer_after_a_delete)
    response = ask(client, token, car["id"])
    assert response.status_code == 404
    with client.app.state.sessionmaker() as db:
        assert db.query(ManualQuestion).count() == 0
        assert db.query(AiRequest).count() == 1


def test_a_long_manual_can_be_searched_but_a_whole_one_isnt_offered_twice(
    alex, fake_claude, monkeypatch
):
    client, token, _, car = alex
    upload(client, token, pdf_bytes(PAGES), kind="manual", carId=car["id"])
    fake_claude.reply(answer())
    ask(client, token, car["id"])
    assert "search_manual" not in {t["name"] for t in fake_claude.calls[0].body["tools"]}

    monkeypatch.setattr(manual, "MAX_MANUAL_CHARS", 100)
    fake_claude.use_tools(("search_manual", {"query": "charge port light"}))
    fake_claude.answer_tool(answer(sources=[{"page": 3, "quote": "turns green when charging"}]))
    body = ask(client, token, car["id"], "What does the charge port light mean?").json()
    assert "search_manual" in {t["name"] for t in fake_claude.calls[1].body["tools"]}
    found = fake_claude.calls[2].body["messages"][-1]["content"][0]["content"]
    assert "[Page 3]" in found and "[Page 1]" not in found  # no cover pages in a search
    assert body["sources"] == [{"page": 3, "quote": "turns green when charging"}]


def test_a_lookup_never_sees_private_text_typed_into_the_cars_fields(alex, fake_claude):
    client, token, _, car = alex
    push_one(client, token, "car", car["id"], trim="7SAYGDEE1PF000000")
    fake_claude.use_tools(("web_lookup", {"topic": "tire_pressure"}))
    fake_claude.answer_tool({"summary": "42 psi.", "pages": []})
    fake_claude.answer_tool(answer(from_manual=False, sources=[]))
    ask(client, token, car["id"])
    lookup = fake_claude.calls[1]
    assert lookup.text == "Vehicle: 2023 Tesla Model Y. Topic: recommended tire pressure"


def test_a_car_with_no_make_or_model_gets_no_lookup(alex, fake_claude):
    client, token, _, car = alex
    push_one(client, token, "car", car["id"], make=None, model=None)
    fake_claude.use_tools(("web_lookup", {"topic": "tire_pressure"}))
    fake_claude.answer_tool(answer(from_manual=False, sources=[]))
    ask(client, token, car["id"])
    assert len(fake_claude.calls) == 2, "no lookup ran, and the car's nickname wasn't searched"
    said = fake_claude.calls[1].body["messages"][-1]["content"][0]["content"]
    assert said.startswith("A web lookup needs the car's make and model")


def test_every_tool_checks_their_ai_settings_again(alex, fake_claude):
    from redlyn.core.access import EARLIER_CONSENT_VERSION
    from redlyn.models import AiChoice

    client, token, user_id, car = alex
    fake_claude.use_tools(("car_profile", {}))
    respond = fake_claude._queue.pop()

    def withdraw_then_respond(call, request):
        # Another phone takes the new yes back while the answer is under way.
        with client.app.state.sessionmaker() as db:
            db.get(AiChoice, user_id).consent_version = EARLIER_CONSENT_VERSION
            db.commit()
        return respond(call, request)

    fake_claude._queue.append(withdraw_then_respond)
    response = ask(client, token, car["id"])
    assert (response.status_code, response.json()["error"]) == (409, "ai_settings_changed")
    assert len(fake_claude.calls) == 1, "nothing more went to the provider"
    with client.app.state.sessionmaker() as db:
        assert db.query(ManualQuestion).count() == 0


def test_a_lookups_record_is_saved_before_the_answer_goes_on(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.use_tools(("web_lookup", {"topic": "oil_capacity"}))
    fake_claude.answer_tool({"summary": "6 qt.", "pages": []})
    final = answer(from_manual=False, sources=[])
    seen: list[int] = []

    def count_then_answer(call, request):
        # Seen from another connection: committed, so no write lock is held meanwhile.
        with client.app.state.sessionmaker() as db:
            seen.append(db.query(AiRequest).count())
        return fake_claude._message(call.model, [{"type": "text", "text": json.dumps(final)}])

    fake_claude._queue.append(count_then_answer)
    ask(client, token, car["id"])
    assert seen == [1]


def test_a_quote_is_found_as_whole_words(alex, fake_claude):
    client, token, _, car = alex
    upload(
        client, token,
        pdf_bytes(["Contents of this owner's manual, by section, with tires and loads",
                   "Tires\nCold tire pressure 35 psi, front and rear, for every load."]),
        kind="manual", carId=car["id"],
    )  # fmt: skip
    fake_claude.reply(answer(sources=[{"page": 2, "quote": "5 psi"}]))
    body = ask(client, token, car["id"]).json()
    assert body["manualDocumentId"] is None, "5 psi isn't in 35 psi"


def test_an_admins_key_change_mid_answer_ends_it(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.use_tools(("service_log", {}))
    respond = fake_claude._queue.pop()

    def swap_then_respond(call, request):
        state = client.app.state
        state.server_ai = (state.server_ai[0], object())  # another provider now
        return respond(call, request)

    fake_claude._queue.append(swap_then_respond)
    response = ask(client, token, car["id"])
    assert (response.status_code, response.json()["error"]) == (409, "ai_settings_changed")
    assert len(fake_claude.calls) == 1


def test_a_quote_is_whole_numbers_and_never_cut_to_fit():
    pages = ("Tire care. Use 3.5 psi in the spare. Front 30-35 psi. Cold pressure 42 psi.",)
    check = manual.check_sources
    assert check([manual.ManualCite(page=1, quote="5 psi")], pages, None) == []
    assert check([manual.ManualCite(page=1, quote="35 psi")], pages, None) == []
    (kept,) = check([manual.ManualCite(page=1, quote="Cold pressure 42 psi")], pages, None)
    assert kept["page"] == 1
    # A real start with a made-up end, long enough to be cut: refused, not cut.
    long = "Cold pressure 42 psi. " + "x" * 300
    assert check([manual.ManualCite(page=1, quote=long)], pages, None) == []


def test_a_quote_of_a_range_end_isnt_the_range():
    pages = ("Inflate the spare to 30–35 psi. Cold pressure 42 psi.",)
    assert manual.check_sources([manual.ManualCite(page=1, quote="35 psi")], pages, None) == []


def test_an_answer_for_a_car_corrected_meanwhile_isnt_kept(alex, fake_claude):
    client, token, _, car = alex

    def correct_then_answer(call, request):
        push_one(client, token, "car", car["id"], year=2022)
        return fake_claude._message(
            call.model,
            [{"type": "text", "text": json.dumps(answer(from_manual=False, sources=[]))}],
        )

    fake_claude._queue.append(correct_then_answer)
    response = ask(client, token, car["id"])
    assert (response.status_code, response.json()["error"]) == (409, "car_changed")
    with client.app.state.sessionmaker() as db:
        assert db.query(ManualQuestion).count() == 0
        assert db.query(AiRequest).count() == 1, "what it cost is kept"


def _identity(client, car_id):
    from redlyn.garage.specs import identity

    with client.app.state.sessionmaker() as db:
        return identity(db.get(Car, car_id))


def test_an_answer_is_kept_for_the_car_it_was_asked_about(alex, fake_claude):
    # Asked about the car as it was, then corrected on the phone while AI answered.
    # The saved answer stays the old car's: a Retry for the corrected car isn't handed it, before
    # or after the correction syncs, and sync says which car it was for.
    client, token, _, car = alex
    question_id = "0b7e9d2c-3f4a-4c5b-9e6d-7a8b9c0d1e2f"
    before = _identity(client, car["id"])
    fake_claude.reply(answer(from_manual=False, sources=[]))
    first = ask(client, token, car["id"], id=question_id, carIdentity=before)
    assert first.status_code == 201, first.text
    assert first.json()["carIdentity"] == before

    corrected = before.replace("2023|", "2022|", 1)
    retry = ask(client, token, car["id"], id=question_id, carIdentity=corrected, attempt="tap-1")
    assert (retry.status_code, retry.json()["error"]) == (409, "car_changed")
    push_one(client, token, "car", car["id"], year=2022)
    assert _identity(client, car["id"]) == corrected
    again = ask(client, token, car["id"], id=question_id, carIdentity=corrected, attempt="tap-2")
    assert (again.status_code, again.json()["error"]) == (409, "car_changed")
    assert len(fake_claude.calls) == 1, "nothing asked or paid for again"

    (listed,) = client.get(f"/api/cars/{car['id']}/manual/questions", headers=bearer(token)).json()[
        "items"
    ]
    assert listed["carIdentity"] == before, "the phone can tell it's for the car before"
    same = ask(client, token, car["id"], id=question_id, carIdentity=before)
    assert same.status_code == 200, "a retry for the car it was asked about gets it back"


def test_a_question_about_a_car_thats_different_here_isnt_asked(alex, fake_claude):
    client, token, _, car = alex
    before = _identity(client, car["id"])
    push_one(client, token, "car", car["id"], model="Model 3")  # corrected on another phone
    fake_claude.reply(answer(from_manual=False, sources=[]))
    response = ask(client, token, car["id"], carIdentity=before)
    assert (response.status_code, response.json()["error"]) == (409, "car_changed")
    assert fake_claude.calls == []
    with client.app.state.sessionmaker() as db:
        assert db.query(ManualQuestion).count() == 0
        assert db.query(AiRequest).count() == 0, "nothing paid for"
    ok = ask(client, token, car["id"], carIdentity=_identity(client, car["id"]))
    assert ok.status_code == 201, ok.text


def test_an_older_phone_without_the_car_still_gets_answers(alex, fake_claude):
    client, token, _, car = alex
    fake_claude.reply(answer(from_manual=False, sources=[]))
    response = ask(client, token, car["id"])
    assert response.status_code == 201, response.text
    assert response.json()["carIdentity"] == _identity(client, car["id"])


def test_a_change_during_a_lookup_stops_everything_and_keeps_the_cost(alex, fake_claude):
    from redlyn.models import AiChoice

    client, token, user_id, car = alex
    fake_claude.use_tools(("web_lookup", {"topic": "tire_pressure"}))
    respond = fake_claude._queue.pop()

    def lookup_then_withdraw(call, request):
        # The outer answer asks for a lookup; while it's being sent, AI is turned off.
        response = respond(call, request)
        with client.app.state.sessionmaker() as db:
            db.get(AiChoice, user_id).choice = "off"
            db.commit()
        return response

    fake_claude._queue.append(lookup_then_withdraw)
    response = ask(client, token, car["id"])
    assert (response.status_code, response.json()["error"]) == (409, "ai_settings_changed")
    assert len(fake_claude.calls) == 1, "neither the lookup nor another round went out"
    with client.app.state.sessionmaker() as db:
        (logged,) = db.query(AiRequest).all()
        assert (logged.ok, logged.error) == (False, "settings_changed")


def test_a_quote_is_read_the_way_the_page_means_it():
    pages = ("Capacity 3,5 L with filter. Inflate the spare to 30 – 35 psi.",)
    check = manual.check_sources
    assert check([manual.ManualCite(page=1, quote="5 L with filter")], pages, None) == []
    assert check([manual.ManualCite(page=1, quote="35 psi")], pages, None) == []
    assert check([manual.ManualCite(page=1, quote="3,5 L with filter")], pages, None)


def test_a_quote_is_checked_with_the_statement_around_it():
    pages = ("Brake fluid. Don't use DOT 4. Change the oil every 3,500 miles or 30 to 35 days.",)
    assert manual.statement(pages, "use DOT 4", 1) == "don't use dot 4"
    check = manual.check_sources
    assert check([manual.ManualCite(page=1, quote="500 miles")], pages, None) == []
    assert check([manual.ManualCite(page=1, quote="35 days")], pages, None) == []
