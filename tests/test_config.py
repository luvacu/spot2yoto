import pytest

from spot2yoto.config import Settings
from spot2yoto.exceptions import ConfigError


def test_defaults_and_proxy():
    assert Settings.load({}).public_base_url == "http://127.0.0.1:8080"
    settings = Settings.load(
        {"PUBLIC_BASE_URL": "https://nas.example/", "TRUSTED_PROXY": "true"}
    )
    assert settings.trusted_proxy and settings.public_base_url == "https://nas.example"


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.org",
        "https://user:pw@example.org",
        "http://localhost",
        "https://*.test",
        "https://example.org/path",
        "https://nas?x",
        "https://nas:65536",
        "https://not valid",
        "ftp://127.0.0.1",
    ],
)
def test_invalid_origins(origin):
    with pytest.raises(ConfigError):
        Settings.load({"PUBLIC_BASE_URL": origin})


@pytest.mark.parametrize(
    "env",
    [
        {"TRUSTED_PROXY": "2"},
        {"SPOT2YOTO_DATA_DIR": "../data"},
        {"SPOT2YOTO_CACHE_DIR": "/"},
    ],
)
def test_bad_env(env):
    with pytest.raises(ConfigError):
        Settings.load(env)
