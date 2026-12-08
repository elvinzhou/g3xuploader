"""The ntfy backend: payload, auth, limits, config checks, and that it replaces email via config."""

import json
from types import SimpleNamespace

import pytest

from avcardtool.core.config import Config, NotificationsConfig
from avcardtool.notifications import BACKENDS, NotificationManager
from avcardtool.notifications.backends import ntfy
from avcardtool.notifications.backends.ntfy import NtfyBackend
from avcardtool.notifications.base import NotificationEvent, Severity

TOPIC = "avcardtool-test-topic"


def event(severity=Severity.INFO, body="Body text", **data):
    return NotificationEvent(event_type="test", severity=severity, title="Safe to remove: G3X card",
                             body=body, data=data, timestamp="2026-12-08T10:00:00")


@pytest.fixture
def posts(monkeypatch):
    sent = []

    def post(self, url, payload, headers, auth):
        sent.append(SimpleNamespace(url=url, payload=payload, headers=headers, auth=auth))
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(NtfyBackend, "_post", post)
    return sent


def test_registered():
    assert BACKENDS["ntfy"] is NtfyBackend


def test_publishes_json_to_the_server_root(posts):
    result = NtfyBackend({"topic": TOPIC}).send(event())
    assert result.success and result.backend == "ntfy"
    [p] = posts
    assert p.url == "https://ntfy.sh/"
    assert p.payload["topic"] == TOPIC
    assert p.payload["title"] == "AVCardTool: Safe to remove: G3X card"
    assert p.payload["message"].startswith("Body text")
    assert p.payload["priority"] == 3 and p.headers == {} and p.auth is None
    json.dumps(p.payload)


@pytest.mark.parametrize("severity, priority", [(Severity.INFO, 3), (Severity.WARNING, 4), (Severity.ERROR, 5)])
def test_severity_sets_priority(posts, severity, priority):
    NtfyBackend({"topic": TOPIC}).send(event(severity))
    assert posts[0].payload["priority"] == priority and posts[0].payload["tags"]


def test_self_hosted_server_with_token(posts):
    NtfyBackend({"server": "https://ntfy.example.com/", "topic": TOPIC, "token": "tk_madeup"}).send(event())
    assert posts[0].url == "https://ntfy.example.com/"
    assert posts[0].headers == {"Authorization": "Bearer tk_madeup"}


def test_username_and_password(posts):
    NtfyBackend({"topic": TOPIC, "username": "pi", "password": "pw"}).send(event())
    assert posts[0].auth == ("pi", "pw")


def test_long_messages_are_cut_below_the_limit(posts):
    NtfyBackend({"topic": TOPIC}).send(event(body="é" * 5000))
    message = posts[0].payload["message"]
    assert len(message.encode("utf-8")) <= ntfy.MAX_MESSAGE_BYTES
    assert message.endswith("(cut short)")


def test_page_link_becomes_click_action(posts):
    NtfyBackend({"topic": TOPIC}).send(event(page_url="https://example.com/fw"))
    assert posts[0].payload["click"] == "https://example.com/fw"


def test_http_error_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(NtfyBackend, "_post",
                        lambda *a: SimpleNamespace(status_code=403, text="forbidden"))
    result = NtfyBackend({"topic": TOPIC}).send(event())
    assert not result.success and "403" in result.message


def test_network_error_is_reported_not_raised(monkeypatch):
    def boom(*a):
        raise ConnectionError("no route")
    monkeypatch.setattr(NtfyBackend, "_post", boom)
    result = NtfyBackend({"topic": TOPIC}).send(event())
    assert not result.success and "no route" in result.message


@pytest.mark.parametrize("cfg, problem", [
    ({}, "topic is required"),
    ({"topic": "https://ntfy.sh/x"}, "topic must be a name"),
    ({"topic": TOPIC, "server": "ftp://x"}, "http(s) URL"),
    ({"topic": TOPIC, "server": "http://ntfy.example.com"}, "plain http"),
    ({"topic": TOPIC, "token": "t", "username": "u"}, "not both"),
])
def test_config_problems(cfg, problem, posts):
    backend = NtfyBackend(cfg)
    assert any(problem in p for p in backend.validate_config())
    assert not backend.send(event()).success and posts == []


def test_plain_http_to_this_machine_is_allowed():
    assert NtfyBackend({"topic": TOPIC, "server": "http://localhost:8080"}).validate_config() == []


def test_ntfy_instead_of_email_is_a_config_switch(tmp_path, posts):
    cfg = NotificationsConfig(enabled=True, backends={
        "email": {"enabled": False, "smtp_host": "smtp.example.com"},
        "ntfy": {"enabled": True, "topic": TOPIC},
    })
    manager = NotificationManager(cfg, tmp_path)
    assert [b.name for b in manager.backends] == ["ntfy"]
    results = manager.notify(NotificationEvent("card_safe_to_remove", Severity.INFO, "Safe to remove", "x"))
    assert [r.backend for r in results] == ["ntfy"] and results[0].success
    assert len(posts) == 1


def test_disabled_ntfy_sends_nothing(tmp_path, posts):
    cfg = NotificationsConfig(enabled=True, backends={"ntfy": {"enabled": False, "topic": TOPIC}})
    assert NotificationManager(cfg, tmp_path).notify(event()) == []
    assert posts == []


def test_config_validation_covers_ntfy(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "system": {"data_dir": str(tmp_path / "data")},
        "notifications": {"enabled": True, "backends": {"ntfy": {"enabled": True}}},
    }))
    with pytest.raises(ValueError, match="ntfy: topic is required"):
        Config(config_path=path).validate()


def test_default_config_lists_ntfy_disabled(tmp_path):
    cfg = Config.generate_default(tmp_path / "config.json")
    assert cfg.notifications.backends["ntfy"]["enabled"] is False
