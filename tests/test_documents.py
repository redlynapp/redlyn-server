"""Documents: uploads, safe types and sizes, files behind auth, expiry, edits and deletes."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest
from garage_kit import (
    HEIC_HEAD,
    account,
    created,
    jpeg_bytes,
    pdf_bytes,
    png_bytes,
    push_one,
    row,
    uid,
    upload,
)
from helpers import bearer

from redlyn.core.timestamps import utcnow
from redlyn.documents import service, storage
from redlyn.garage.common import local_today, zone_or_utc
from redlyn.models import Car, Document, FuelFillup, Reminder, ServiceRecord


@pytest.fixture
def alex(client):
    token, user_id = account(client)
    return client, token, user_id


def _error(response, status, code):
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"] == code and body["message"]
    return body["message"]


# --- Uploading -------------------------------------------------------------------------------


def test_upload_stores_the_file_under_the_users_folder(alex, tmp_path):
    client, token, user_id = alex
    car = created(client, token, "car", name="Model Y")
    data = jpeg_bytes()

    response = upload(
        client,
        token,
        data,
        kind="registration",
        filename="reg.jpg",
        content_type="image/jpeg",
        carId=car["id"],
        title="  DMV card ",
        issuedOn="2026-03-01",
        expiresOn="2027-03-31",
        notes="In the glovebox",
    )

    assert response.status_code == 201, response.text
    doc = response.json()
    assert doc["mime"] == "image/jpeg"
    assert doc["sizeBytes"] == len(data)
    assert doc["sha256"] == hashlib.sha256(data).hexdigest()
    assert doc["fileUrl"] == f"/api/documents/{doc['id']}/file"
    assert (doc["title"], doc["expiresOn"], doc["carId"]) == ("DMV card", "2027-03-31", car["id"])
    stored = tmp_path / "data" / "files" / user_id / f"{doc['id']}.jpg"
    assert stored.read_bytes() == data
    assert not any(p.name.startswith(".upload-") for p in stored.parent.iterdir())
    assert row(client, Document, doc["id"]).sync_seq > 0


@pytest.mark.parametrize(
    ("data", "claimed", "mime", "suffix"),
    [
        (png_bytes(), "image/png", "image/png", ".png"),
        (pdf_bytes(), "application/pdf", "application/pdf", ".pdf"),
        (HEIC_HEAD, "image/heic", "image/heic", ".heic"),
        # The bytes decide, not what the client claims.
        (jpeg_bytes(), "application/pdf", "image/jpeg", ".jpg"),
        (png_bytes(), "text/html", "image/png", ".png"),
    ],
)
def test_types_come_from_the_bytes(alex, tmp_path, data, claimed, mime, suffix):
    client, token, user_id = alex
    response = upload(client, token, data, kind="other", content_type=claimed)
    assert response.status_code == 201, response.text
    doc = response.json()
    assert doc["mime"] == mime
    assert (tmp_path / "data" / "files" / user_id / f"{doc['id']}{suffix}").exists()


def test_heif_brand_is_heif(alex):
    client, token, _ = alex
    heif = b"\x00\x00\x00\x14ftypmif1\x00\x00\x00\x00mif1" + b"\x00" * 40
    assert upload(client, token, heif, kind="photo").json()["mime"] == "image/heif"
    assert storage.sniff(HEIC_HEAD) == "image/heic"


@pytest.mark.parametrize(
    "data",
    [
        b"<html><script>alert(1)</script></html>",
        b"GIF89a" + b"\x00" * 20,
        b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00avifmif1",
        b"plain text",
    ],
)
def test_other_types_are_refused(alex, tmp_path, data):
    client, token, user_id = alex
    response = upload(client, token, data, kind="other", content_type="image/jpeg")
    _error(response, 415, "unsupported_media_type")
    folder = tmp_path / "data" / "files" / user_id
    assert not folder.exists() or not any(folder.iterdir())


def test_too_large_is_refused_and_leaves_nothing(alex, tmp_path, monkeypatch):
    client, token, user_id = alex
    monkeypatch.setattr(storage, "MAX_FILE_BYTES", 1000)
    big = jpeg_bytes((400, 400), "blue") + b"\x00" * 2000

    _error(upload(client, token, big, kind="photo"), 413, "too_large")
    folder = tmp_path / "data" / "files" / user_id
    assert not folder.exists() or not any(folder.iterdir())


def test_body_too_large_is_refused_before_parsing(alex, monkeypatch):
    client, token, _ = alex
    monkeypatch.setattr(storage, "MAX_FILE_BYTES", 10)
    monkeypatch.setattr(storage, "_FORM_SLACK", 100)
    response = upload(client, token, jpeg_bytes((200, 200)), kind="photo")
    _error(response, 413, "too_large")


def test_empty_file_is_invalid(alex):
    client, token, _ = alex
    _error(upload(client, token, b"", kind="photo"), 415, "unsupported_media_type")


def test_upload_needs_a_kind_and_a_file(alex):
    client, token, _ = alex
    assert _error(
        upload(client, token, jpeg_bytes(), kind=None), 422, "invalid_request"
    ).startswith("kind:")
    bad_kind = upload(client, token, jpeg_bytes(), kind="passport")
    assert _error(bad_kind, 422, "invalid_request").startswith("kind:")
    no_file = client.post("/api/documents", data={"kind": "photo"}, headers=bearer(token))
    _error(no_file, 400, "bad_request")
    just_fields = client.post(
        "/api/documents",
        files={"kind": (None, "photo")},
        headers=bearer(token),
    )
    assert _error(just_fields, 422, "invalid_request") == "file: Field required"


def test_upload_needs_multipart(alex):
    client, token, _ = alex
    response = client.post("/api/documents", json={"kind": "photo"}, headers=bearer(token))
    _error(response, 400, "bad_request")


def test_bad_fields_are_invalid(alex):
    client, token, _ = alex
    bad_date = upload(client, token, jpeg_bytes(), kind="smog", expiresOn="next year")
    assert _error(bad_date, 422, "invalid_request").startswith("expiresOn:")
    bad_id = upload(client, token, jpeg_bytes(), kind="smog", id="nope")
    assert _error(bad_id, 422, "invalid_request").startswith("id:")
    no_car = upload(client, token, jpeg_bytes(), kind="smog", carId=uid())
    assert _error(no_car, 422, "invalid_request") == "carId: There's no such car."


def test_upload_needs_sign_in(client):
    _error(upload(client, None, jpeg_bytes(), kind="photo"), 401, "unauthorized")


def test_retrying_an_upload_with_its_id_returns_the_first_one(alex):
    client, token, _ = alex
    doc_id = uid()
    first = upload(client, token, jpeg_bytes(), kind="photo", id=doc_id, title="First")
    retry = upload(client, token, png_bytes(), kind="receipt", id=doc_id, title="Second")

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json() == first.json()


def test_overlapping_retries_of_one_upload_keep_the_saved_file(alex, monkeypatch):
    """The phone gives up waiting and sends the upload again while the first is still saving:
    both pass the "already saved?" check, one insert wins. The loser must remove only its own
    file, never the one the saved document points at, and answer like a retry."""
    import importlib

    documents_router = importlib.import_module("redlyn.documents.router")

    client, token, user_id = alex
    doc_id = uid()
    photo = jpeg_bytes()
    first = upload(client, token, photo, kind="photo", id=doc_id)
    assert first.status_code == 201

    real = documents_router._retried_upload
    calls = {"n": 0}

    def not_saved_yet_on_the_first_look(db, user, document_id):
        calls["n"] += 1
        return None if calls["n"] == 1 else real(db, user, document_id)

    monkeypatch.setattr(documents_router, "_retried_upload", not_saved_yet_on_the_first_look)
    second = upload(client, token, photo, kind="photo", id=doc_id)

    assert second.status_code == 200
    assert second.json() == first.json()
    served = client.get(f"/api/documents/{doc_id}/file", headers=bearer(token))
    assert served.status_code == 200
    assert served.content == photo
    folder = client.app.state.settings.files_dir / user_id
    assert len([p for p in folder.iterdir() if not p.name.startswith(".")]) == 1


def test_reused_ids_from_others_or_deleted_are_refused(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    doc = upload(client, alex_token, jpeg_bytes(), kind="photo").json()

    _error(upload(client, sam_token, jpeg_bytes(), kind="photo", id=doc["id"]), 409, "conflict")
    push_one(client, alex_token, "document", doc["id"], deleted=True)
    _error(upload(client, alex_token, jpeg_bytes(), kind="photo", id=doc["id"]), 404, "not_found")


# --- Reading ---------------------------------------------------------------------------------


def test_file_comes_back_with_safe_headers_and_an_etag(alex):
    client, token, _ = alex
    data = pdf_bytes()
    doc = upload(client, token, data, kind="manual", title="Owner's Manual <2023>").json()

    response = client.get(doc["fileUrl"], headers=bearer(token))

    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["etag"] == f'"{doc["sha256"]}"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "private, no-cache"
    disposition = response.headers["content-disposition"]
    assert disposition == 'inline; filename="Owners-Manual-2023.pdf"'

    for tag in (f'"{doc["sha256"]}"', f'W/"{doc["sha256"]}"', f'"x", "{doc["sha256"]}"', "*"):
        cached = client.get(doc["fileUrl"], headers={**bearer(token), "If-None-Match": tag})
        assert cached.status_code == 304, tag
        assert cached.content == b""
    stale = client.get(doc["fileUrl"], headers={**bearer(token), "If-None-Match": '"nope"'})
    assert stale.status_code == 200


def test_files_need_auth_and_the_owner(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    alex_token, _ = account(client)
    sam_token, _ = account(client, "sam@example.com")
    doc = upload(client, alex_token, jpeg_bytes(), kind="photo").json()

    _error(client.get(doc["fileUrl"]), 401, "unauthorized")
    _error(client.get(doc["fileUrl"], headers=bearer(sam_token)), 404, "not_found")
    _error(client.get(f"/api/documents/{doc['id']}", headers=bearer(sam_token)), 404, "not_found")
    listed = client.get("/api/documents", headers=bearer(sam_token)).json()
    assert listed == {"items": [], "nextCursor": None}


def test_a_missing_file_is_a_plain_404(alex, tmp_path):
    client, token, user_id = alex
    doc = upload(client, token, jpeg_bytes(), kind="photo").json()
    (tmp_path / "data" / "files" / user_id / f"{doc['id']}.jpg").unlink()
    _error(client.get(doc["fileUrl"], headers=bearer(token)), 404, "not_found")


def test_resolve_never_leaves_the_files_folder(tmp_path):
    files = tmp_path / "files"
    files.mkdir()
    with pytest.raises(Exception) as caught:
        storage.resolve(files, "../../etc/passwd")
    assert getattr(caught.value, "code", None) == "not_found"
    assert storage.resolve(files, "u/x.jpg") == (files / "u" / "x.jpg").resolve()


def test_list_filters_and_pages(alex):
    client, token, _ = alex
    car = created(client, token, "car", name="Model Y")
    ids = [
        upload(client, token, jpeg_bytes(), kind="photo", carId=car["id"]).json()["id"],
        upload(client, token, jpeg_bytes(), kind="receipt").json()["id"],
        upload(client, token, jpeg_bytes(), kind="photo").json()["id"],
    ]

    def listing(query=""):
        return client.get(f"/api/documents{query}", headers=bearer(token)).json()

    assert {d["id"] for d in listing()["items"]} == set(ids)
    assert [d["id"] for d in listing(f"?carId={car['id']}")["items"]] == [ids[0]]
    assert {d["id"] for d in listing("?kind=photo")["items"]} == {ids[0], ids[2]}
    first = listing("?limit=2")
    second = listing(f"?limit=2&cursor={first['nextCursor']}")
    assert len(first["items"]) == 2 and len(second["items"]) == 1
    assert second["nextCursor"] is None
    assert {d["id"] for d in first["items"] + second["items"]} == set(ids)

    bad = client.get("/api/documents?cursor=%%%", headers=bearer(token))
    assert _error(bad, 422, "invalid_request") == "cursor: That cursor isn't valid."
    _error(
        client.get("/api/documents?kind=passport", headers=bearer(token)), 422, "invalid_request"
    )
    _error(client.get("/api/documents?limit=500", headers=bearer(token)), 422, "invalid_request")


# --- Expiry ----------------------------------------------------------------------------------


def test_expiring_shows_only_the_current_card_of_each_kind(alex):
    client, token, user_id = alex
    car = created(client, token, "car", name="Model Y")
    today = local_today(zone_or_utc("UTC"))

    def doc(kind, days, car_id=car["id"]):
        when = (today + timedelta(days=days)).isoformat()
        return upload(client, token, jpeg_bytes(), kind=kind, carId=car_id, expiresOn=when).json()

    last_year = doc("registration", -300)
    current_reg = doc("registration", 20)
    insurance = doc("insurance", -2)
    far = doc("smog", 200)
    warranty = doc("other", 10)

    expiring = client.get("/api/documents?expiringWithinDays=30", headers=bearer(token)).json()
    ids = [d["id"] for d in expiring["items"]]
    assert ids == [insurance["id"], warranty["id"], current_reg["id"]]
    assert last_year["id"] not in ids and far["id"] not in ids

    with client.app.state.sessionmaker() as db:
        notices = service.expiry_notices(db, user_id, today=today)
    stages = {n.document.id: (n.stage, n.days_left) for n in notices}
    assert stages == {insurance["id"]: ("expired", -2), current_reg["id"]: ("30", 20)}


@pytest.mark.parametrize(
    ("days", "stage"), [(31, None), (30, "30"), (8, "30"), (7, "7"), (0, "7"), (-1, "expired")]
)
def test_expiry_stages(days, stage):
    assert service.expiry_stage(days) == stage


# --- Editing and deleting by push ------------------------------------------------------------


def test_details_are_edited_by_push_but_never_created(alex):
    client, token, _ = alex
    doc = upload(client, token, jpeg_bytes(), kind="photo").json()

    edited = push_one(
        client,
        token,
        "document",
        doc["id"],
        title="Front",
        kind="insurance",
        expiresOn="2027-01-01",
        mime="text/html",
        sha256="0" * 64,
    )
    assert edited["status"] == "applied"
    assert edited["record"]["mime"] == "image/jpeg"  # read-only fields stay
    assert edited["record"]["kind"] == "insurance"

    kept_kind = push_one(client, token, "document", doc["id"], kind=None)
    assert kept_kind["record"]["kind"] == "insurance"

    create = push_one(client, token, "document", title="Nope")
    assert create["status"] == "rejected" and create["error"]["error"] == "not_found"


def test_deleting_a_document_unlinks_it_everywhere(alex, tmp_path):
    client, token, user_id = alex
    photo = upload(client, token, jpeg_bytes(), kind="photo").json()
    receipt = upload(client, token, pdf_bytes(), kind="receipt").json()
    car = created(client, token, "car", name="Model Y", photoDocumentId=photo["id"])
    service_row = created(
        client,
        token,
        "serviceRecord",
        carId=car["id"],
        performedOn="2026-10-01",
        title="Oil",
        receiptDocumentId=receipt["id"],
    )
    fill = created(
        client,
        token,
        "fuelFillup",
        carId=car["id"],
        filledAt="2026-10-01T10:00:00Z",
        gallons=10,
        total=40,
        receiptDocumentId=receipt["id"],
    )
    reminder = created(
        client, token, "reminder", title="Reg", dueOn="2027-01-01", documentId=receipt["id"]
    )

    push_one(client, token, "document", photo["id"], deleted=True)
    push_one(client, token, "document", receipt["id"], deleted=True)

    assert row(client, Car, car["id"]).photo_document_id is None
    assert row(client, ServiceRecord, service_row["id"]).receipt_document_id is None
    assert row(client, FuelFillup, fill["id"]).receipt_document_id is None
    assert row(client, Reminder, reminder["id"]).document_id is None
    _error(client.get(photo["fileUrl"], headers=bearer(token)), 404, "not_found")
    # The file stays for 30 days, then the cleanup job removes it.
    path = tmp_path / "data" / "files" / user_id / f"{photo['id']}.jpg"
    assert path.exists()
    settings = client.app.state.settings
    with client.app.state.sessionmaker() as db:
        assert storage.purge_deleted_files(db, settings.files_dir) == 0
        assert (
            storage.purge_deleted_files(db, settings.files_dir, now=utcnow() + timedelta(days=31))
            == 2
        )
        assert (
            storage.purge_deleted_files(db, settings.files_dir, now=utcnow() + timedelta(days=31))
            == 0
        )
    assert not path.exists()
    assert row(client, Document, photo["id"]).deleted_at is not None


def test_delete_user_files(tmp_path):
    files = tmp_path / "files"
    (files / "u1").mkdir(parents=True)
    (files / "u1" / "a.jpg").write_bytes(b"x")
    storage.delete_user_files(files, "u1")
    storage.delete_user_files(files, "u1")  # nothing left: fine
    assert not (files / "u1").exists()
    with pytest.raises(ValueError):
        storage.delete_user_files(files, "../u1")
    assert isinstance(files, Path)


def test_an_account_cant_upload_past_its_storage(make_client):
    client = make_client(USER_STORAGE_MB="1")
    token, user_id = account(client)
    photo = jpeg_bytes((300, 300))
    big = photo + b"\x00" * (700 * 1024)

    assert upload(client, token, big, kind="photo").status_code == 201
    refused = upload(client, token, big, kind="photo")
    assert _error(refused, 413, "too_large").startswith("Your storage is full (1 MB")
    # Nothing was kept from the refused one, and deleting doesn't free room straight away.
    folder = client.app.state.settings.files_dir / user_id
    assert len([p for p in folder.iterdir() if not p.name.startswith(".")]) == 1


def test_cloud_accounts_have_storage_and_self_hosted_ones_dont():
    from redlyn.core.config import Settings

    assert Settings.from_env({"REDLYN_MODE": "cloud"}).user_storage_mb == 2048
    assert Settings.from_env({}).user_storage_mb is None
    assert Settings.from_env({"USER_STORAGE_MB": "500"}).user_storage_mb == 500


def test_uploads_are_limited_per_account(alex, monkeypatch):
    from redlyn.core.ratelimit import Limit

    client, token, _ = alex
    monkeypatch.setattr(storage, "UPLOADS_PER_USER", Limit("uploads_test", 2, 3600))
    assert upload(client, token, jpeg_bytes(), kind="photo").status_code == 201
    assert upload(client, token, jpeg_bytes(), kind="photo").status_code == 201
    _error(upload(client, token, jpeg_bytes(), kind="photo"), 429, "rate_limited")
