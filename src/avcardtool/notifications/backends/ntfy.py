"""
Push notifications through ntfy (https://ntfy.sh or a self-hosted server).

One JSON POST to the server's root URL per event (``{"topic", "title", "message",
"priority", "tags"}``). Severity sets the priority. Protected topics take an access
token (``Authorization: Bearer``) or a username and password (Basic).

On ntfy.sh anyone who knows a topic name can read it, so the topic should be long and
unguessable (the setup wizard suggests one), or use an access token on a reserved topic.
Plain http is allowed only for a server on this machine: anywhere else it would expose
the messages and the token.
"""

from typing import Any, Dict, List
from urllib.parse import urlparse

import requests

from avcardtool.notifications.base import (
    NotificationBackend,
    NotificationEvent,
    NotificationResult,
    Severity,
)

DEFAULT_SERVER = "https://ntfy.sh"

# ntfy priorities: 1 = min, 3 = default, 5 = max
_PRIORITY = {Severity.INFO: 3, Severity.WARNING: 4, Severity.ERROR: 5}
# Tags that ntfy shows as emojis
_TAG = {Severity.INFO: "white_check_mark", Severity.WARNING: "warning", Severity.ERROR: "rotating_light"}

MAX_MESSAGE_BYTES = 4096   # longer messages become attachments on ntfy
MAX_TITLE_BYTES = 1024     # longer titles are rejected
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _clip(text: str, limit: int, marker: str = "\n…(cut short)") -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    keep = limit - len(marker.encode("utf-8"))
    return data[:keep].decode("utf-8", "ignore") + marker


class NtfyBackend(NotificationBackend):
    name = "ntfy"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.server = (config.get("server") or DEFAULT_SERVER).strip().rstrip("/")
        self.topic = (config.get("topic") or "").strip().strip("/")
        self.token = config.get("token") or ""
        self.username = config.get("username") or ""
        self.password = config.get("password") or ""
        self.timeout = float(config.get("timeout", 10.0))

    def validate_config(self) -> List[str]:
        errors = []
        if not self.topic:
            errors.append("ntfy: topic is required")
        elif "/" in self.topic:
            errors.append("ntfy: topic must be a name, not a URL")
        url = urlparse(self.server)
        if url.scheme not in ("http", "https") or not url.hostname:
            errors.append(f"ntfy: server must be an http(s) URL, not {self.server!r}")
        elif url.scheme == "http" and url.hostname not in _LOCAL_HOSTS:
            errors.append("ntfy: plain http is only allowed for a server on this machine — use https")
        if self.token and self.username:
            errors.append("ntfy: set either token or username/password, not both")
        return errors

    def payload(self, event: NotificationEvent) -> Dict[str, Any]:
        message = event.body
        if event.timestamp:
            message = f"{message}\n\n-- \nAVCardTool {event.event_type} at {event.timestamp}"
        payload = {
            "topic": self.topic,
            "title": _clip(f"AVCardTool: {event.title}", MAX_TITLE_BYTES, "…"),
            "message": _clip(message, MAX_MESSAGE_BYTES),
            "priority": _PRIORITY.get(event.severity, 3),
            "tags": [_TAG.get(event.severity, "white_check_mark")],
        }
        page = (event.data or {}).get("page_url")
        if isinstance(page, str) and page.startswith("https://"):
            payload["click"] = page
        return payload

    def send(self, event: NotificationEvent) -> NotificationResult:
        errors = self.validate_config()
        if errors:
            return NotificationResult(self.name, False, "; ".join(errors))
        headers = {}
        auth = None
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        elif self.username:
            auth = (self.username, self.password)
        try:
            response = self._post(f"{self.server}/", self.payload(event), headers, auth)
        except Exception as e:
            return NotificationResult(self.name, False, f"{type(e).__name__}: {e}")
        if 200 <= response.status_code < 300:
            return NotificationResult(self.name, True, f"published to {urlparse(self.server).hostname}")
        detail = (response.text or "").strip()[:200]
        return NotificationResult(self.name, False, f"HTTP {response.status_code}: {detail}")

    def _post(self, url, payload, headers, auth):
        return requests.post(url, json=payload, headers=headers, auth=auth, timeout=self.timeout)
