"""The conflict rules every feature package relies on: last-writer-wins per field, user tags win."""

from datetime import timedelta

import pytest

from redlyn.core import syncing
from redlyn.core.timestamps import format_utc, utcnow
from redlyn.models import Trip, User

NOW = utcnow()
EARLIER = NOW - timedelta(minutes=10)
LATER = NOW - timedelta(minutes=1)


@pytest.fixture
def trip(db):
    user = User(id="u1", email="alex@example.com", password_hash="x")
    db.add(user)
    row = Trip(user_id="u1", started_at=EARLIER, ended_at=NOW, miles=12.34)
    db.add(row)
    db.flush()
    return row


def _tag(tag, source):
    return {"tag": tag, "tag_source": source, "tag_reason": f"{source} says {tag}"}


def test_newer_field_wins_older_is_ignored(db, trip):
    assert syncing.merge(db, trip, {"notes": "later"}, LATER) == ["notes"]
    assert syncing.merge(db, trip, {"notes": "earlier"}, EARLIER) == []

    assert trip.notes == "later"
    assert trip.field_clock["notes"] == format_utc(LATER)


def test_fields_merge_independently(db, trip):
    syncing.merge(db, trip, {"notes": "from phone", "purpose": "client visit"}, LATER)

    applied = syncing.merge(db, trip, {"notes": "stale", "miles": 13.0}, EARLIER)

    assert applied == ["miles"]
    assert (trip.notes, trip.miles, trip.purpose) == ("from phone", 13.0, "client visit")


def test_user_tag_beats_a_newer_ai_tag(db, trip):
    syncing.merge(db, trip, _tag("business", "user"), EARLIER)

    assert syncing.merge(db, trip, _tag("personal", "ai"), LATER) == []
    assert (trip.tag, trip.tag_source, trip.status) == ("business", "user", "sorted")


def test_user_tag_replaces_a_newer_rule_tag(db, trip):
    syncing.merge(db, trip, _tag("commute", "rule") | {"confidence": 0.99}, LATER)

    syncing.merge(db, trip, {"tag": "business", "tag_source": "user"}, EARLIER)

    assert (trip.tag, trip.tag_source) == ("business", "user")
    assert trip.confidence is None  # the tag fields travel together
    assert trip.tag_reason is None


def test_user_tags_are_last_writer_wins_between_themselves(db, trip):
    syncing.merge(db, trip, _tag("business", "user"), LATER)
    syncing.merge(db, trip, _tag("personal", "user"), EARLIER)

    assert trip.tag == "business"


def test_clearing_a_tag_puts_the_trip_back_in_the_ask_list(db, trip):
    syncing.merge(db, trip, _tag("business", "ai"), EARLIER)
    assert trip.status == "sorted"

    syncing.merge(db, trip, {"tag": None, "tag_source": "user"}, LATER)

    assert (trip.tag, trip.status) == (None, "needs_answer")


def test_a_fast_phone_clock_counts_as_now(db, trip):
    syncing.merge(db, trip, {"notes": "from the future"}, NOW + timedelta(days=1))

    assert syncing.merge(db, trip, {"notes": "now"}, utcnow()) == ["notes"]


def test_every_write_gets_a_higher_change_number(db, trip):
    syncing.merge(db, trip, {"notes": "one"}, LATER)
    first = trip.sync_seq
    syncing.touch(db, trip, ["deleted_at"])

    assert first >= 1
    assert trip.sync_seq == first + 1
    assert db.get(User, "u1").sync_seq == trip.sync_seq
