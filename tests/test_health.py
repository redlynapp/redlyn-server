from helpers import signup


def test_health_needs_no_auth_and_matches_contract(make_client):
    client = make_client(SETUP_TOKEN="", ADMIN_EMAIL="alex@example.com")
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {
        "name": "redlyn",
        "version": "1.0.0",
        "mode": "selfhost",
        # No accounts yet: the first one needs the setup code, ADMIN_EMAIL or not.
        "signupsAllowed": False,
        "setupRequired": True,
        "features": [
            "calendar_tags",
            "on_device_ai",
            "move_in",
            "auto_recall_checks",
            "quiet_sorting",
            "car_specs",
        ],
    }


def test_health_reports_signups_closed_after_first_account(client):
    signup(client)

    assert client.get("/api/health").json()["signupsAllowed"] is False


def test_health_reports_signups_open_when_allowed(make_client):
    client = make_client(SIGNUPS_ALLOWED="true")
    signup(client)

    assert client.get("/api/health").json()["signupsAllowed"] is True


def test_health_reports_cloud_mode(make_client):
    client = make_client(REDLYN_MODE="cloud")

    assert client.get("/api/health").json()["mode"] == "cloud"
