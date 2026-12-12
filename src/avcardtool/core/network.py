"""
Wait for the network before talking to online services.

A card inserted while the Pi boots is read as soon as udev sees it, often
before Wi-Fi has connected or DNS works. Uploading then fails with
"Temporary failure in name resolution"; waiting a little first avoids that.
"""

import logging
import socket
import time
from typing import Callable, Iterable

logger = logging.getLogger(__name__)


def hosts_resolve(hosts: Iterable[str]) -> bool:
    """True if every host name resolves."""
    for host in hosts:
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except (socket.gaierror, UnicodeError, OSError):
            return False
    return True


def wait_for_hosts(
    hosts: Iterable[str],
    timeout: float,
    interval: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """
    Wait until every host in ``hosts`` resolves, for at most ``timeout`` seconds.

    Returns True once they all resolve (immediately when ``hosts`` is empty),
    False if they still don't when the time is up.
    """
    hosts = sorted({h for h in hosts if h})
    if not hosts:
        return True
    deadline = clock() + max(0.0, timeout)
    while True:
        if hosts_resolve(hosts):
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            logger.warning(f"Network not available after {timeout:.0f}s: cannot resolve {', '.join(hosts)}")
            return False
        sleep(min(interval, remaining))
