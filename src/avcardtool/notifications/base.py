"""
Core types for the notifications system.

Events are produced by the automatic processing flows (auto-process and
navdata auto-update) and delivered by NotificationManager through the
configured backends. See NOTIFICATIONS_DESIGN.md for the full design.
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List

# Kernel names a card reader gets (sdg1, sdi, mmcblk0p1). A reader that resets, or a card
# moved to another slot, comes back under a different one, so they are left out when
# deciding whether a message only repeats an earlier one.
_DEVICE_NAMES = re.compile(r"\b(?:sd[a-z]{1,3}|mmcblk\d+(?:p(?=\d)))\d*\b")


_NUMBERS = re.compile(r"\d+")


def failure_step(message: str) -> str:
    """
    Which step failed, without why: the part of ``message`` before its first ": ".

    A failing card does not fail the same way twice. Its reader resets and comes back under
    another name, and the reason for one failed step changes from run to run ("target is
    busy", "Timeout was reached", "Input/output error", "not a mountable filesystem"). What
    the user needs to hear about once is the step: "The flight logs could not be read",
    "could not unmount sdX", "Firmware step failed for sdX". Reader names and counts are
    left out too ("3 flight log(s) could not be read").
    """
    head = (message or "").split(": ", 1)[0].strip().rstrip(".")
    return _NUMBERS.sub("N", _DEVICE_NAMES.sub("sdX", head))


class Severity(str, Enum):
    INFO = "info"        # flights processed, navdata installed
    WARNING = "warning"  # partial failure (some uploads failed, file errors)
    ERROR = "error"      # auth expired, install failed, nothing delivered


@dataclass
class NotificationEvent:
    event_type: str          # "flights_processed" | "navdata_updated" | ...
    severity: Severity
    title: str               # short; becomes the email subject
    body: str                # multi-line human-readable text
    data: Dict[str, Any] = field(default_factory=dict)
    timestamp: str = ""      # ISO-8601 local time; filled by the manager if empty
    # Log lines gathered when a failure is sent (log_context.build_log_details). Kept out
    # of body so that the repeat check, which hashes title and body, isn't defeated by them.
    details: str = ""


@dataclass
class NotificationResult:
    backend: str
    success: bool
    message: str = ""


class NotificationBackend(ABC):
    """
    Base class for notification delivery backends.

    Backends must be constructible from their config dict alone and must
    report delivery failures via NotificationResult rather than raising —
    a notification failure can never break the processing pipeline.
    """

    name = "base"

    def __init__(self, config: Dict[str, Any]):
        self.config = config

    @abstractmethod
    def send(self, event: NotificationEvent) -> NotificationResult:
        """Deliver a single event."""

    def validate_config(self) -> List[str]:
        """Return human-readable configuration problems (empty list = OK)."""
        return []
