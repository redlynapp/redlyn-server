from pathlib import Path

import pytest

from redlyn.core.config import ConfigError, Settings


def test_defaults():
    settings = Settings.from_env({})

    assert settings.mode == "selfhost"
    assert settings.signups_allowed is False
    assert settings.data_dir == Path("/data")
    assert settings.database_url == "sqlite:////data/redlyn.sqlite"
    assert settings.anthropic_api_key is None


def test_reads_env():
    settings = Settings.from_env(
        {
            "PUBLIC_URL": "https://miles.example.com/",
            "REDLYN_MODE": "Cloud",
            "SIGNUPS_ALLOWED": "yes",
            "DATA_DIR": "/srv/redlyn",
            "ANTHROPIC_API_KEY": " ",
            "RECEIPT_INGEST_KEY": "abc",
        }
    )

    assert settings.public_url == "https://miles.example.com"
    assert settings.mode == "cloud"
    assert settings.signups_allowed is True
    assert settings.files_dir == Path("/srv/redlyn/files")
    assert settings.anthropic_api_key is None  # blank means unset
    assert settings.receipt_ingest_key == "abc"


@pytest.mark.parametrize(
    "env", [{"REDLYN_MODE": "hosted"}, {"SIGNUPS_ALLOWED": "maybe"}], ids=["mode", "signups"]
)
def test_rejects_bad_values(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env)
