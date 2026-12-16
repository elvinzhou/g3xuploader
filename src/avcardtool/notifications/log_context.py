"""
Log lines attached to warning and error notifications.

So that an alert can be diagnosed from the email alone, without logging in to the Pi
to run journalctl, failure notifications carry:

  * the last lines this run logged (kept in memory by RecentLogHandler, which
    setup_logging installs), and
  * recent kernel messages about the card's reader (I/O errors, resets), read with
    ``journalctl -k`` or ``dmesg``. These need the service user to be allowed to read
    the kernel log (the ``adm`` or ``systemd-journal`` group); when it is not, that
    section is left out.

Nothing here may raise: the notification is sent with whatever could be gathered.
"""

import collections
import logging
import re
import subprocess
import threading
from typing import Iterable, List, Optional

# Records kept in memory for the current run; the email shows the last APP_LINES.
BUFFER_SIZE = 500
APP_LINES = 40
# Kernel messages from the last KERNEL_MINUTES, at most KERNEL_LINES of them.
KERNEL_MINUTES = 15
KERNEL_LINES = 25
_LINE_MAX = 300
_COMMAND_TIMEOUT = 5.0

_DEVICE_NAME = re.compile(r"\b(sd[a-z]{1,3}|mmcblk\d+)(?:p?\d+)?\b")
# Kernel messages worth showing even when they don't name the card's reader.
_KERNEL_TROUBLE = re.compile(
    r"I/O error|EIO|reset|timed? ?out|offline|FAT-fs|exfat|Buffer I/O|"
    r"disconnect|error|fail",
    re.IGNORECASE,
)


class RecentLogHandler(logging.Handler):
    """Keeps the most recent log records of this process in memory."""

    def __init__(self, capacity: int = BUFFER_SIZE, level: int = logging.INFO):
        super().__init__(level)
        self.records = collections.deque(maxlen=capacity)
        self._buffer_lock = threading.Lock()
        self.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        # Third-party chatter (HTTP connection pools) crowds out the app's own lines.
        if not record.name.startswith(("avcardtool", "root")) and record.levelno < logging.WARNING:
            return
        try:
            line = self.format(record)
        except Exception:
            return
        with self._buffer_lock:
            self.records.append(line)

    def lines(self, limit: int = APP_LINES) -> List[str]:
        with self._buffer_lock:
            recent = list(self.records)
        return recent[-limit:] if limit else recent


_handler: Optional[RecentLogHandler] = None


def install_recent_log_handler(root: Optional[logging.Logger] = None) -> RecentLogHandler:
    """Attach the in-memory handler to the root logger (once per process)."""
    global _handler
    root = root or logging.getLogger()
    if _handler is None:
        _handler = RecentLogHandler()
    if _handler not in root.handlers:
        root.addHandler(_handler)
    return _handler


def recent_app_lines(limit: int = APP_LINES) -> List[str]:
    return _handler.lines(limit) if _handler is not None else []


def device_names(*texts: str) -> List[str]:
    """Kernel disk names (sdg, mmcblk0) mentioned in ``texts``, partition numbers dropped."""
    names = []
    for text in texts:
        for match in _DEVICE_NAME.finditer(text or ""):
            if match.group(1) not in names:
                names.append(match.group(1))
    return names


def _run(cmd: List[str]) -> Optional[List[str]]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=_COMMAND_TIMEOUT)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return [ln for ln in proc.stdout.splitlines() if ln.strip()]


def _read_kernel_log(minutes: int) -> Optional[List[str]]:
    lines = _run(["journalctl", "-k", "--no-pager", "-q", "-o", "short",
                  "--since", f"-{minutes}min"])
    if lines is not None:
        return lines
    # dmesg can't select by time; the tail is a fair stand-in for the last few minutes.
    lines = _run(["dmesg", "-T"])
    return lines[-300:] if lines is not None else None


def recent_kernel_lines(devices: Iterable[str], minutes: int = KERNEL_MINUTES,
                        limit: int = KERNEL_LINES) -> Optional[List[str]]:
    """
    Recent kernel messages about ``devices`` or about storage trouble generally.
    None when the kernel log can't be read.
    """
    lines = _read_kernel_log(minutes)
    if lines is None:
        return None
    devices = list(devices)
    by_device = re.compile(r"\b(?:" + "|".join(map(re.escape, devices)) + r")\d*\b") \
        if devices else None
    picked = [ln for ln in lines
              if (by_device and by_device.search(ln)) or _KERNEL_TROUBLE.search(ln)]
    return picked[-limit:]


def _clip(line: str) -> str:
    return line if len(line) <= _LINE_MAX else line[:_LINE_MAX - 1] + "…"


def build_log_details(*texts: str) -> str:
    """
    The text appended to a failure notification: this run's recent log lines and
    recent kernel messages about the reader named in ``texts``. '' when there is none.
    """
    sections = []
    app = recent_app_lines()
    if app:
        sections.append("Recent log (this run):\n" + "\n".join("  " + _clip(ln) for ln in app))
    try:
        kernel = recent_kernel_lines(device_names(*texts))
    except Exception:
        kernel = None
    if kernel:
        sections.append(f"Kernel messages (last {KERNEL_MINUTES} min):\n"
                        + "\n".join("  " + _clip(ln) for ln in kernel))
    return "\n\n".join(sections)
