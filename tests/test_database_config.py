import pytest

from email_system import create_app, db
from email_system.database_config import resolve_database_url


BASE = "postgresql://test:p%40ss%23word@postgres:5432/mailpilot?sslmode=require&connect_timeout=8"


def config(**overrides):
    return dict(DATABASE_URL=BASE, DATABASE_REMOTE_ENABLED="true",
                DATABASE_REMOTE_HOST="192.0.2.10", DATABASE_REMOTE_PORT="5432", **overrides)


@pytest.mark.parametrize("base", [BASE, "", "host=postgres dbname=mailpilot"])
def test_disabled_preserves_original_database_configuration(base):
    settings = config()
    settings.update(DATABASE_URL=base, DATABASE_REMOTE_ENABLED="false", DATABASE_REMOTE_PORT="invalid")
    assert resolve_database_url(settings) == base


def test_remote_override_preserves_encoded_credentials_database_and_ssl_options():
    assert resolve_database_url(config()) == BASE.replace("@postgres:5432", "@192.0.2.10:5432")


@pytest.mark.parametrize("host,expected", [("host.docker.internal", "host.docker.internal"),
                                         ("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")])
def test_tunnel_and_ipv6_addresses(host, expected):
    settings = config()
    settings.update(DATABASE_REMOTE_HOST=host, DATABASE_REMOTE_PORT="15432")
    assert resolve_database_url(settings) == BASE.replace("@postgres:5432", f"@{expected}:15432")


@pytest.mark.parametrize("field,value", [
    ("DATABASE_URL", ""), ("DATABASE_URL", "sqlite:///local.db"),
    ("DATABASE_URL", BASE + "&host=other"), ("DATABASE_URL", BASE + "&hostaddr=127.0.0.1"),
    ("DATABASE_URL", BASE + "&port=1"), ("DATABASE_URL", BASE + "&service=other"),
    ("DATABASE_REMOTE_HOST", ""), ("DATABASE_REMOTE_HOST", "https://example.com"),
    ("DATABASE_REMOTE_HOST", "server@other"), ("DATABASE_REMOTE_HOST", "server?host=other"),
    ("DATABASE_REMOTE_PORT", "0"), ("DATABASE_REMOTE_PORT", "65536"),
    ("DATABASE_REMOTE_PORT", "wrong"),
])
def test_invalid_remote_settings_fail_before_connecting(field, value):
    settings = config()
    settings[field] = value
    with pytest.raises(ValueError):
        resolve_database_url(settings)


def test_runtime_resolves_remote_database_before_database_initialization(monkeypatch):
    monkeypatch.setattr(db, "init_db", lambda: None)
    app = create_app({**config(), "START_WORKER": False})
    assert app.config["DATABASE_URL"] == BASE.replace("@postgres:5432", "@192.0.2.10:5432")


def test_testing_runtime_keeps_isolated_database_even_if_remote_environment_is_enabled(monkeypatch):
    monkeypatch.setenv("DATABASE_REMOTE_ENABLED", "true")
    monkeypatch.setenv("DATABASE_URL", BASE)
    app = create_app({"TESTING": True})
    assert app.config["DATABASE_URL"] == ""
    with app.context():
        assert db.get_db().execute("SELECT COUNT(*) AS n FROM mail_accounts").fetchone()["n"] == 0
