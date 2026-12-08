"""Notification delivery backends."""

from avcardtool.notifications.backends.email_smtp import EmailBackend
from avcardtool.notifications.backends.ntfy import NtfyBackend

# Registry of backend name -> class, mirroring the UPLOADERS pattern.
# Adding a backend is one module plus one entry here.
BACKENDS = {
    "email": EmailBackend,
    "ntfy": NtfyBackend,
}

__all__ = ["BACKENDS", "EmailBackend", "NtfyBackend"]
