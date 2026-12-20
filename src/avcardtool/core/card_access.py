"""
Who may touch a card, and when: coordination between avcardtool jobs.

Two jobs start when a card is inserted (flight logs, and databases + firmware) and a
scheduled one scans every card daily. All of them use cards through this module, which
guarantees three things:

* Only one job at a time has a card mounted. ``CardAccess`` takes an exclusive flock on
  ``<data_dir>/cards/<device>.lock``, mounts, and unmounts before letting go, whoever had
  mounted the card. Jobs keep these sections short: nothing is downloaded or uploaded inside.
* The card written to is the one that was identified. Writes only go to a mount made inside
  the locked section, whose volume ID (asked from the kernel) matches.
* The last job to finish with a card tells the user it can be taken out. Every job holds a
  shared flock on ``<device>.jobs`` from start to end, so "last" survives a crashed job.

flocks disappear with the process that holds them, so a dead job never blocks a card.
"""

import json
import logging
import os
import re
import signal
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

from avcardtool.core.utils import mount_device, unmount_block_device

try:
    import fcntl
except ImportError:      # Windows: no unattended jobs there
    fcntl = None

logger = logging.getLogger(__name__)

# Only mounts below these directories (udisks2's, and mount_device's fallback) are ever
# unmounted; /boot/firmware, /mnt/... belong to the system or the user.
MANAGED_ROOTS = ("/media/", "/run/media/")

LOCK_WAIT = 3600.0                    # longest wait for another job to finish with a card
FINAL_LOCK_WAIT = 60.0
UNMOUNT_RETRY_DELAYS = (1, 2, 4, 8)   # seconds before each further attempt
MOUNT_RETRY_DELAYS = (2, 5, 10)       # after a udisks timeout or a device it cannot find yet
# udisksctl errors seen with resetting readers, and polkit refusing a mount while it is
# still starting at boot (its rule for the service user isn't loaded yet); anything else
# is not worth retrying.
TRANSIENT_MOUNT_ERRORS = ("Timeout was reached", "Error connecting to the udisks daemon",
                          "Error looking up object for device", "NotAuthorizedCanObtain")
PARTNER_WAIT = 30.0                   # how long the first insert job waits for the other to start
REPEAT_QUIET = 600.0                  # see _is_repeat()
REPEAT_MAX = 3600.0
REPEAT_BAD_WINDOW = 86400.0           # see _recent_bad()
FAILING_RUNS = 3                      # failed visits within REPEAT_BAD_WINDOW: see CardRun.resting()
UNMOUNT_STEP = "The card could not be unmounted"

JOB_LOGS = "logs"
JOB_NAVDATA = "navdata"
INSERT_JOBS = {JOB_LOGS, JOB_NAVDATA}  # both started by the udev rule
JOB_NAMES = {JOB_LOGS: "flight log", JOB_NAVDATA: "database/firmware"}


class CardBusyError(RuntimeError):
    """Another avcardtool job kept the card for too long."""


class StaleCardError(RuntimeError):
    """The card that is mounted is not the card that is in the reader / was identified."""


# ---------------------------------------------------------------------------
# What the system knows about a card
# ---------------------------------------------------------------------------

class Mount(NamedTuple):
    target: str
    source: str
    readonly: bool
    id: Optional[str] = None      # the kernel's mount ID: a new mount gets a new one

    @property
    def managed(self) -> bool:
        return self.target.startswith(MANAGED_ROOTS)


def list_mounts(device: Optional[Path] = None) -> List[Mount]:
    """Current mounts (of one device). Raises RuntimeError if they cannot be listed."""
    cmd = ['findmnt', '-J', '-l', '-o', 'TARGET,SOURCE,OPTIONS,ID']
    if device is not None:
        cmd += ['-S', str(device)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        rows = json.loads(result.stdout).get('filesystems', []) if result.stdout.strip() else []
    except (OSError, ValueError) as e:
        raise RuntimeError(f"cannot list mounts: {e}") from e
    found: Dict[str, Mount] = {}
    for r in rows:      # a sandboxed unit lists each mount twice
        options = (r.get('options') or '').split(',')
        mount_id = str(r['id']) if r.get('id') is not None else None
        found[r['target']] = Mount(r['target'], (r.get('source') or '').split('[')[0], 'ro' in options, mount_id)
    return list(found.values())


def _disk_of(device: str) -> str:
    """/dev/sda1 -> sda, /dev/mmcblk0p1 -> mmcblk0"""
    name = Path(device).name
    m = re.match(r'(mmcblk\d+|nvme\d+n\d+)p\d+$', name)
    return m.group(1) if m else name.rstrip('0123456789')


def on_system_disk(device: Path) -> bool:
    """True when any partition of this disk is mounted outside the removable-media directories."""
    return any(m.source.startswith('/dev/') and _disk_of(m.source) == _disk_of(str(device)) and not m.managed
               for m in list_mounts())


def device_info(device: Path) -> Dict[str, str]:
    """
    Label, size and volume ID of the device as udev recorded them.

    The service user cannot open the raw device, so this is the result of udev's last probe.
    It is normally refreshed on insertion, but not when a card is swapped under a live mount.
    """
    try:
        result = subprocess.run(['lsblk', '-J', '-d', '-o', 'LABEL,SIZE,UUID', str(device)],
                                capture_output=True, text=True, check=False, timeout=10)
        row = json.loads(result.stdout)['blockdevices'][0]
        return {k: str(v).strip() for k, v in row.items() if v}
    except (OSError, ValueError, LookupError, subprocess.SubprocessError):
        return {}


def media_sequence(device: Path) -> Optional[str]:
    """
    Identifies one stay of one card in the reader (within this boot), or None.

    The kernel gives a disk a new ``diskseq`` whenever it appears or reports a media change.
    """
    try:
        disk = (Path('/sys/class/block') / device.name).resolve(strict=True)
        if (disk / 'partition').exists():
            disk = disk.parent
        boot = Path('/proc/sys/kernel/random/boot_id').read_text()[:8]
        return f"{boot}-{(disk / 'diskseq').read_text().strip()}"
    except OSError:
        return None


def reader_timeouts(device: Path) -> Optional[Tuple[str, int]]:
    """
    (reader, count of its commands that timed out) for the reader holding ``device``, or None.

    A reader that hangs on a card times out, resets and re-reads the card, and udev then
    reports the card as inserted again, with a new diskseq like a real insert. The reader
    stays connected through a reset, so its SCSI device and timeout count (iotmo_cnt)
    survive it; taking a card out and putting it back times nothing out.
    """
    try:
        disk = (Path('/sys/class/block') / device.name).resolve(strict=True)
        if (disk / 'partition').exists():
            disk = disk.parent
        scsi = (disk / 'device').resolve(strict=True)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text()[:8]
        return f"{boot}-{scsi.name}", int((scsi / 'iotmo_cnt').read_text().strip(), 0)
    except (OSError, ValueError):
        return None


FAT_IOCTL_GET_VOLUME_ID = 0x80047213


def mounted_volume_id(mount_point: str) -> Optional[str]:
    """
    Volume ID of the FAT filesystem mounted here ("1234-ABCD"), or None if it is not FAT.

    The kernel read it from the card when it was mounted; asking needs no privileges.
    Raises RuntimeError when the mount point cannot be read at all.
    """
    if fcntl is None:
        return None
    try:
        fd = os.open(mount_point, os.O_RDONLY)
    except OSError as e:
        raise RuntimeError(f"cannot read {mount_point}: {e}") from e
    try:
        value = struct.unpack('I', fcntl.ioctl(fd, FAT_IOCTL_GET_VOLUME_ID, b'\0' * 4))[0]
        return f"{value >> 16:04X}-{value & 0xFFFF:04X}"
    except OSError:
        return None
    finally:
        os.close(fd)


def _different(a: Optional[str], b: Optional[str]) -> bool:
    """True when both are FAT volume IDs (XXXX-XXXX) and they differ."""
    pattern = r'[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}$'
    return bool(a and b and re.match(pattern, a) and re.match(pattern, b) and a.upper() != b.upper())


def mount_with_retries(device: Path, readonly: bool, log: Optional[logging.Logger] = None) -> Path:
    """mount_device(), tried again a few times when udisks times out or cannot find the device yet."""
    for delay in MOUNT_RETRY_DELAYS + (None,):
        try:
            # udisks only: the jobs run as a service user, and mount's fallback needs root
            return mount_device(device, readonly=readonly, fallback=False)
        except RuntimeError as e:
            if delay is None or not any(t in str(e) for t in TRANSIENT_MOUNT_ERRORS):
                raise
            (log or logger).info(f"Mounting {device} failed ({e}); trying again in {delay} s")
            time.sleep(delay)
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Locks and small state files in <data_dir>/cards/
# ---------------------------------------------------------------------------

def _cards_dir(data_dir) -> Path:
    path = Path(data_dir) / "cards"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _open_lock(path: Path) -> int:
    # Read-only is enough for flock and works on a file another user created.
    return os.open(path, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC, 0o644)


def _flock(fd: int, mode: int, wait: float, on_wait: Optional[Callable[[], None]] = None) -> bool:
    if fcntl is None:
        return True
    deadline = time.monotonic() + wait
    waiting = False
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            if not waiting and on_wait:
                on_wait()
            waiting = True
            time.sleep(min(1.0, max(0.01, deadline - time.monotonic())))


_LOCK_EX = fcntl.LOCK_EX if fcntl else 0
_LOCK_SH = fcntl.LOCK_SH if fcntl else 0
_held = threading.local()     # device locks of this thread, so nested commands don't deadlock


@contextmanager
def card_lock(data_dir, device: Path, wait: Optional[float] = None,
              on_wait: Optional[Callable[[], None]] = None) -> Iterator[None]:
    """Exclusive use of the card in ``device``. Raises CardBusyError after ``wait`` seconds."""
    try:
        path = _cards_dir(data_dir) / f"{Path(device).name}.lock"
    except OSError as e:
        raise RuntimeError(f"cannot create the card lock: {e}") from e
    held = _held.__dict__.setdefault('paths', set())
    if path in held:
        yield
        return
    try:
        fd = _open_lock(path)
    except OSError as e:
        raise RuntimeError(f"cannot create the card lock: {e}") from e
    try:
        if not _flock(fd, _LOCK_EX, LOCK_WAIT if wait is None else wait, on_wait):
            raise CardBusyError(f"{device} is in use by another avcardtool job")
        held.add(path)
        try:
            yield
        finally:
            held.discard(path)
    finally:
        os.close(fd)


def mounted_device(directory: Path) -> Optional[Path]:
    """The block device mounted exactly at ``directory``, or None for a plain directory."""
    if not os.path.ismount(directory):
        return None
    try:
        real = os.path.realpath(directory)
        source = next((m.source for m in list_mounts() if m.target == real), "")
    except RuntimeError:
        return None
    return Path(source) if source.startswith('/dev/') else None


@contextmanager
def _json_state(path: Path) -> Iterator[Dict[str, Any]]:
    """Read-modify-write a small JSON file under its own short-lived lock."""
    fd = _open_lock(path.with_name(path.name + ".mutex"))
    try:
        _flock(fd, _LOCK_EX, 30)
        try:
            data = json.loads(path.read_text())
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=2))
            os.replace(tmp, path)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# One job's use of one card
# ---------------------------------------------------------------------------

class Card:
    """What this job knows about, and did to, the card in one reader."""

    def __init__(self, run: "CardRun", device: Path):
        self.run = run
        self.device = Path(device)
        self.info = device_info(self.device)
        self.expected_id: Optional[str] = self.info.get('uuid')
        self.insert = media_sequence(self.device)
        self.avionics: Optional[str] = None
        self.aircraft: Optional[str] = None
        self.done: List[str] = []         # lines for the "safe to remove" message
        self.problems: List[str] = []
        self.wrote = False                # something was written to the card
        self.worked = False               # something new was done with it (also without writing)
        self.unmount_error: Optional[str] = None
        self.exchanged = False            # unmount_error is a swapped card, not a busy one
        self.mounted_seq: Optional[str] = None   # media_sequence when the current mount was first seen
        self.own_mount = False            # the current mount was made by this job
        self._jobs_fd: Optional[int] = None

    def problem(self, message: str) -> None:
        """Something the user should know before using the card."""
        if message not in self.problems:
            self.problems.append(message)

    def take_errors(self, issues: list, since: int = 0) -> None:
        """
        Make the ERRORs ``issues`` gained since index ``since``, while this card was being
        handled, problems of this card: its own message then tells them, and the job sends
        no failure message of its own about the same thing.
        """
        for severity, message in issues[since:]:
            if severity == "ERROR" and not message.startswith("could not unmount"):
                self.problem(message)

    # -- registration ----------------------------------------------------

    def _state(self):
        return _json_state(_cards_dir(self.run.data_dir) / f"{self.device.name}.json")

    def register(self) -> None:
        """Announce this job, so that others don't call the card finished before it is."""
        fd = _open_lock(_cards_dir(self.run.data_dir) / f"{self.device.name}.jobs")
        if not _flock(fd, _LOCK_SH, 120):
            os.close(fd)
            raise RuntimeError(f"cannot register for {self.device}")
        self._jobs_fd = fd
        with self._state() as st:
            if st.get("insert") != self.insert:
                # Another card (or another stay of this one): old reports are void.
                for key in ("reports", "active", "seen"):
                    st.pop(key, None)
                st["insert"] = self.insert
            st.setdefault("active", {})[self.run.token] = {
                "job": self.run.job, "trigger": self.run.trigger, "wrote": False}
            if self.run.trigger == "insert" and self.run.job not in st.setdefault("seen", []):
                st["seen"].append(self.run.job)

    def note_write(self) -> None:
        self.wrote = self.worked = True
        if self._jobs_fd is not None:
            with self._state() as st:
                if self.run.token in st.get("active", {}):
                    st["active"][self.run.token]["wrote"] = True

    def _note_mount(self, seq: Optional[str], volume: Optional[str], mount: Mount) -> None:
        self.mounted_seq = seq
        if not self.run.dry_run:
            with self._state() as st:
                st["mounted"] = {"seq": seq, "volume": volume, "ro": mount.readonly, "id": mount.id}

    def turned_readonly(self, mount: Mount) -> bool:
        """
        True when this mount is read-only now but was read-write when a job first saw it: the
        kernel does that after filesystem errors. A mount that was read-only from the start
        (this tool and udisks mount read-only on purpose) says nothing about damage.
        """
        if not mount.readonly:
            return False
        with self._state() as st:
            known = st.get("mounted") or {}
        return known.get("ro") is False and known.get("seq") == self.mounted_seq and (
            not known.get("id") or not mount.id or known["id"] == mount.id)

    # -- mounts ----------------------------------------------------------

    def current_mount(self) -> Optional[Mount]:
        """The card's mount; one below /media is preferred when there are several."""
        mounts = sorted(list_mounts(self.device), key=lambda m: not m.managed)
        return mounts[0] if mounts else None

    def adopt(self, mount: Mount) -> None:
        """Start tracking a mount this job did not make."""
        if self.mounted_seq is not None:
            return
        self.own_mount = False
        volume = mounted_volume_id(mount.target)
        with self._state() as st:
            known = st.get("mounted") or {}
        now = media_sequence(self.device)
        if known.get("id") and mount.id:
            # The mount ID says for sure whether this is the mount a job saw before.
            same = known["id"] == mount.id
        else:
            same = bool(known.get("seq") and not _different(volume, known.get("volume"))
                        and ((volume and known.get("volume") == volume) or known["seq"] == now))
        if same:
            self.mounted_seq = known["seq"]       # left over from an earlier job
        else:
            self._note_mount(now, volume, mount)

    def swapped(self, mount: Mount) -> Optional[str]:
        """Why this mount does not belong to the card now in the reader (None = no sign of that)."""
        now = media_sequence(self.device)
        changed = bool(self.mounted_seq and now and now != self.mounted_seq)
        if not changed and not self.own_mount:
            # A mount made from the medium under our lock is fresher than udev's record.
            changed = _different(mounted_volume_id(mount.target), device_info(self.device).get('uuid'))
        if not changed:
            return None
        # A reader that resets also gets a new diskseq with the same card still in. The two
        # cases cannot be told apart reliably (udev's volume ID can be stale), so both are
        # treated as a swap: unmounting a writable mount then could write the cached
        # directory of one card onto another.
        return (f"the reader {self.device} reported a new medium while {mount.target} was mounted (the card "
                f"was taken out or exchanged, or the reader reset). Nothing more is written to it, and it was "
                f"not unmounted because that could write old data onto whatever card is in the reader now. "
                f"Take the card out, run 'udisksctl unmount -b {self.device}' with the reader empty, check "
                f"the card on a computer, then insert it again")

    def unmount(self) -> Optional[str]:
        """
        Unmount the card, retrying while it is busy. Returns an error, or None once the
        system no longer lists it as mounted. Never lazy or forced; call with the card lock held.
        """
        error = "unknown error"
        for delay in (0,) + tuple(UNMOUNT_RETRY_DELAYS) + (None,):
            if delay:
                time.sleep(delay)
            try:
                mounts = [m for m in list_mounts(self.device) if m.managed]
                if not mounts:
                    self.mounted_seq, self.own_mount = None, False
                    with self._state() as st:
                        st.pop("mounted", None)
                    return None
                if delay is None:
                    break
                self.adopt(mounts[0])
                swapped = self.swapped(mounts[0])
                if swapped and not mounts[0].readonly:
                    # Unmounting a writable FAT mount writes the old card's boot sector
                    # and cached directory to whatever is in the reader now.
                    self.exchanged = True
                    return swapped
                unmount_block_device(self.device, Path(mounts[0].target))
            except (RuntimeError, OSError) as e:
                error = str(e)
                self.run.log.info(f"Unmounting {self.device} failed, retrying: {e}")
        return f"could not unmount {self.device}: {error}"

    def access(self, issues: Optional[list] = None) -> "CardAccess":
        return CardAccess(self, issues)


class CardAccess:
    """
    A locked section in which one job uses a card (context manager).

    ``inspect()`` gives a mount to read from, ``writable()`` one to write to. Leaving the
    section unmounts the card, also when it was mounted before; a failure is added to
    ``issues`` as an ERROR. In a dry run a mount that was already there is left alone.
    """

    def __init__(self, card: Card, issues: Optional[list] = None):
        self.card = card
        self.issues = issues
        self._lock = None
        self._we_mounted = False
        self._writing = False

    def __enter__(self) -> "CardAccess":
        dev, log = self.card.device, self.card.run.log
        self._lock = card_lock(self.card.run.data_dir, dev,
                               on_wait=lambda: log.info(f"Waiting for another avcardtool job to finish with {dev}"))
        try:
            self._lock.__enter__()
        except BaseException:
            self._lock = None
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.release()

    def _check(self, mount: Mount) -> Path:
        card = self.card
        swapped = card.swapped(mount)
        if swapped:
            raise StaleCardError(swapped)
        actual = mounted_volume_id(mount.target)
        if _different(actual, card.expected_id):
            # expected_id comes from udev, which can lag behind; refusing is the safe side.
            raise StaleCardError(f"the filesystem mounted from {card.device} has volume ID {actual}, but the "
                                 f"card was listed as {card.expected_id}; not writing to it. Take it out "
                                 f"and insert it again")
        return Path(mount.target)

    def inspect(self) -> Path:
        """Mount point to read from: the existing mount, or a new read-only one."""
        card = self.card
        mount = card.current_mount()
        if mount is None:
            target = mount_with_retries(card.device, readonly=True, log=card.run.log)
            mount = card.current_mount() or Mount(str(target), str(card.device), True)
            self._mounted(mount)
        else:
            card.adopt(mount)
        return self._check(mount)

    def writable(self) -> Path:
        """
        Mount point to write to. An existing mount is never trusted for this: the card is
        unmounted and mounted again, so the kernel reads it afresh, and then identified.
        """
        card = self.card
        mount = card.current_mount()
        if mount is not None and not mount.managed:     # mounted by the user: only usable as it is
            card.adopt(mount)
            if mount.readonly:
                raise RuntimeError(f"{card.device} is mounted read-only at {mount.target}")
            path = self._check(mount)
        else:
            if mount is not None:
                card.adopt(mount)
                if card.turned_readonly(mount):
                    raise RuntimeError(
                        f"{card.device} was mounted read-write and the kernel made it read-only, which it "
                        f"does after filesystem errors: the card may be damaged, so it is not written to")
                error = card.unmount()
                if error:
                    raise RuntimeError(f"cannot remount {card.device} for writing: {error}")
            target = mount_with_retries(card.device, readonly=False, log=card.run.log)
            mount = card.current_mount() or Mount(str(target), str(card.device), False)
            self._mounted(mount)
            if mount.readonly:
                raise RuntimeError(f"{card.device} can only be mounted read-only (write-protected or damaged)")
            path = self._check(mount)
        self._writing = True
        card.note_write()
        return path

    def _mounted(self, mount: Mount) -> None:
        card = self.card
        card.own_mount = self._we_mounted = True
        card._note_mount(media_sequence(card.device), mounted_volume_id(mount.target), mount)
        card.run.log.info(f"Mounted {card.device} {'read-only' if mount.readonly else 'read-write'} "
                          f"at {mount.target}")

    def release(self) -> None:
        """Unmount and let the next job have the card. May be called early; never raises."""
        if self._lock is None:
            return
        card, log = self.card, self.card.run.log
        try:
            if card.run.dry_run and not self._we_mounted:
                return
            if self._writing:
                mount = card.current_mount()
                if mount is not None and mount.readonly:
                    self._report(f"the filesystem on {card.device} reported errors while it was being written "
                                 f"and became read-only: the card may be damaged")
                    card.problems.append("The card's filesystem reported errors while it was being written. "
                                         "It may be damaged and its contents incomplete.")
            card.unmount_error = card.unmount()
            if card.unmount_error:
                self._report(card.unmount_error)
            else:
                log.info(f"{card.device} is unmounted")
        except Exception as e:
            card.unmount_error = f"could not unmount {card.device}: {e}"
            self._report(card.unmount_error)
        finally:
            lock, self._lock = self._lock, None
            lock.__exit__(None, None, None)

    def _report(self, message: str) -> None:
        self.card.run.log.error(message)
        if self.issues is not None:
            self.issues.append(("ERROR", message))


# ---------------------------------------------------------------------------
# One command's use of any number of cards
# ---------------------------------------------------------------------------

class CardRun:
    """
    The cards one unattended command handles (context manager).

    Whatever way the command ends (return, exception, sys.exit, SIGTERM from systemd), every
    card it registered is unmounted, and the last job to finish with a card sends the
    "safe to remove" message through ``notifier`` (returns a NotificationManager or None).
    """

    def __init__(self, data_dir, job: str, log: logging.Logger, device: Optional[Path] = None,
                 dry_run: bool = False, notifier: Optional[Callable[[], Any]] = None):
        self.data_dir = Path(data_dir)
        self.job = job
        self.log = log
        self.dry_run = dry_run
        self.notifier = notifier
        if device is None:
            self.trigger = "scheduled"
        else:
            # Set by the units the udev rule starts, as opposed to a command typed by hand
            self.trigger = "insert" if os.environ.get("AVCARDTOOL_TRIGGER") == "insert" else "manual"
        self.token = f"{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
        self.cards: Dict[str, Card] = {}
        self.interrupted = False
        self._old_handler: Any = None

    def card(self, device, expected_id: Optional[str] = None) -> Card:
        """The (registered) card in ``device``. ``expected_id``: its volume ID as the caller knows it."""
        key = str(device)
        card = self.cards.get(key)
        if card is None:
            card = Card(self, Path(key))
            if not self.dry_run:
                try:
                    card.register()
                except (OSError, RuntimeError) as e:
                    self.log.warning(f"Could not register this job for {key}: {e}")
            self.cards[key] = card
        if expected_id:
            card.expected_id = expected_id
        return card

    def resting(self, volume: Optional[str]) -> Optional[str]:
        """
        Why unattended jobs leave this card alone for now, or None.

        A card that failed FAILING_RUNS times within a day (a failing card resets its reader,
        and every reset starts the jobs again) is left alone until a day after the last of
        them; its message said so. A command typed by hand always goes ahead.
        """
        if self.trigger == "manual" or not volume:
            return None
        until = resting_until(self.data_dir, volume)
        if until is None:
            return None
        return (f"it failed {FAILING_RUNS} times within a day; left alone until "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}")

    def free_first(self, infos) -> Iterator[Any]:
        """Yield cards (anything with ``device_path``), those in use by another job last."""
        busy = []
        for info in infos:
            try:
                with card_lock(self.data_dir, Path(info.device_path), wait=0):
                    pass
            except CardBusyError:
                busy.append(info)
                continue
            except RuntimeError:
                pass
            yield info
        yield from busy

    # -- lifetime --------------------------------------------------------

    def __enter__(self) -> "CardRun":
        # Needed at the very end; import now in case an update replaces the files meanwhile.
        import avcardtool.notifications.events  # noqa: F401
        if threading.current_thread() is threading.main_thread():
            def on_term(signum, frame):
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                raise KeyboardInterrupt("terminated")
            self._old_handler = signal.signal(signal.SIGTERM, on_term)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._old_handler is not None:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)       # don't interrupt the clean-up
        self.interrupted = bool(exc_type and issubclass(exc_type, KeyboardInterrupt))
        crashed = exc_type is not None and not issubclass(exc_type, (SystemExit, KeyboardInterrupt))
        try:
            events = []
            for card in self.cards.values():
                if crashed:
                    card.problems.append(f"The {JOB_NAMES[self.job]} job failed: {exc}")
                elif self.interrupted:
                    card.problems.append(f"The {JOB_NAMES[self.job]} job was interrupted before it finished.")
                try:
                    self._close(card)
                except Exception:
                    self.log.exception(f"Could not finish with {card.device}")
            # Every card is unmounted before any message is sent
            deadline = time.monotonic() + PARTNER_WAIT
            for card in self.cards.values():
                try:
                    events.append(self._conclude(card, deadline))
                except Exception:
                    self.log.exception(f"Could not finish with {card.device}")
            for message in events:
                if message:
                    self._send(*message)
        finally:
            if self._old_handler is not None:
                signal.signal(signal.SIGTERM, self._old_handler)

    def _close(self, card: Card) -> None:
        """Unmount (unless another job is using the card: then that job does) and file the report."""
        if self.dry_run:
            return
        try:
            with card_lock(self.data_dir, card.device, wait=0):
                card.unmount_error = card.unmount()
                if card.unmount_error:
                    self.log.error(card.unmount_error)
        except CardBusyError:
            card.unmount_error = None
        if card._jobs_fd is None:
            return
        with card._state() as st:
            st.get("active", {}).pop(self.token, None)
            if st.get("insert") == card.insert:
                st.setdefault("reports", []).append({
                    "job": self.job, "trigger": self.trigger, "wrote": card.wrote, "worked": card.worked,
                    "done": card.done, "problems": card.problems,
                    "avionics": card.avionics, "aircraft": card.aircraft,
                    "label": card.info.get("label"), "size": card.info.get("size"),
                    "volume": card.expected_id,
                })

    def _conclude(self, card: Card, deadline: float):
        """If this was the last job on the card, return (event, memory key, record) to send."""
        if card._jobs_fd is None:
            return None
        try:
            if self.trigger == "insert" and not self.interrupted:
                self._await_partner(card, deadline)
            # Not atomic, but the kernel drops our shared lock before it looks at the
            # others: of several jobs finishing at once, the last one always gets it.
            if not _flock(card._jobs_fd, _LOCK_EX, 0):
                self.log.info(f"Another avcardtool job still needs {card.device}")
                return None
            return _conclude_card(card)
        finally:
            os.close(card._jobs_fd)
            card._jobs_fd = None

    def _await_partner(self, card: Card, deadline: float) -> None:
        """The udev rule starts two jobs, one a few seconds later: don't say "done" in between."""
        while time.monotonic() < deadline and media_sequence(card.device) == card.insert:
            with card._state() as st:
                if not st.get("reports") or INSERT_JOBS <= set(st.get("seen", [])):
                    return
            time.sleep(min(0.5, PARTNER_WAIT / 10))

    def unreported(self, issues: list) -> list:
        """
        The ``issues`` no card's message will carry: problems of a card in this run, and its
        unmount errors, go out with that card ("safe to remove" or "do NOT remove").
        """
        if self.dry_run:
            return list(issues)
        problems = {p for card in self.cards.values() for p in card.problems}
        devices = [str(card.device) for card in self.cards.values()]
        return [(severity, message) for severity, message in issues
                if message not in problems
                and not (message.startswith("could not unmount")
                         and any(d in message for d in devices))]

    def _send(self, event, key: str, record: Dict[str, Any]) -> None:
        try:
            manager = self.notifier() if self.notifier else None
            if manager is None:
                return
            if any(r.success for r in manager.notify(event)):
                with _json_state(_cards_dir(self.data_dir) / "messages") as memory:
                    memory[key] = record
        except Exception:
            self.log.exception("Could not send the card message")


def card_messages_on(manager, dry_run: bool) -> bool:
    """
    True when each card handled by an unattended job gets its own message at the end
    ("safe to remove", "check it" or "do NOT remove") listing what was done and what failed.
    The job then sends no message of its own about that card.
    """
    return bool(manager is not None and not dry_run
                and getattr(manager, "active", False) and manager.event_enabled("card_safe_to_remove"))


def release_abandoned(data_dir, log: logging.Logger, notifier: Optional[Callable[[], Any]] = None) -> int:
    """
    Finish with cards whose last job was killed before it could (run by ExecStopPost).
    Does nothing for cards a live job is using. Returns the number of cards concluded.
    """
    run = CardRun(data_dir, JOB_NAVDATA, log, notifier=notifier)
    messages, count = [], 0
    for path in sorted(_cards_dir(data_dir).glob("*.json")):
        fd = _open_lock(path.with_suffix(".jobs"))
        try:
            if not _flock(fd, _LOCK_EX, 0):
                continue
            with _json_state(path) as st:
                unfinished = bool(st.get("active") or st.get("reports"))
                insert = st.get("insert")
            if not unfinished:
                continue
            card = Card(run, Path("/dev") / path.stem)
            card.insert = insert
            count += 1
            messages.append(_conclude_card(card))
        except Exception:
            log.exception(f"Could not release {path.stem}")
        finally:
            os.close(fd)
    for message in messages:
        if message:
            run._send(*message)
    return count


# ---------------------------------------------------------------------------
# The "safe to remove" message
# ---------------------------------------------------------------------------

def _reader_was_reset(last: Dict[str, Any], reader: Optional[Tuple[str, int]]) -> bool:
    """Whether the reader that last reported this card has timed out (and reset) since."""
    return (reader is not None and last.get("reader") == reader[0]
            and isinstance(last.get("timeouts"), int) and reader[1] > last["timeouts"])


def _reader_record(reader: Optional[Tuple[str, int]]) -> Dict[str, Any]:
    return {"reader": reader[0], "timeouts": reader[1]} if reader else {}


def _is_repeat(last: Dict[str, Any], problems: bool, now: float, reset: bool = False) -> bool:
    """
    Whether a message about an untouched card would only repeat the previous one.

    A reader that resets makes udev report its card as inserted again, possibly many times.
    When the reader's timeout count shows it reset since the last message (``reset``), the
    card never left it: stay quiet however long ago that was. Otherwise (no count, or the card
    moved to another reader) stay quiet while repeats come within REPEAT_QUIET of each other,
    but for no more than REPEAT_MAX after the last message. A real re-insert is silent for
    10 minutes at most unless the reader keeps resetting. Bad news, or good news after bad,
    is never a repeat here; the caller holds back bad news it already sent (_recent_bad()).
    """
    if last.get("unsafe") or (problems and not last.get("problems")):
        return False
    if reset:
        return True
    return (0 <= now - last.get("last", 0) < REPEAT_QUIET
            and 0 <= now - last.get("sent", 0) < REPEAT_MAX)


def _recent_bad(last: Dict[str, Any], now: float) -> Dict[str, float]:
    """
    The bad news already sent about this card in the last REPEAT_BAD_WINDOW: step -> when.

    A failing card left in a reader that keeps resetting is read again every 10-30 minutes
    and fails again, at a hangar where nobody can take it out, each time in other words
    ("target is busy", "Timeout was reached", an I/O error, "not a mountable filesystem").
    Bad news is therefore compared by the steps that failed (failure_step), with "could not
    be unmounted" as one more step: when nothing new was done and every step was already
    reported for this card in the last day, no message. A step that has not failed in the
    last day, or good news, is sent at once.
    """
    bad = last.get("bad")
    if not isinstance(bad, dict):
        return {}
    return {k: v for k, v in bad.items()
            if isinstance(v, (int, float)) and 0 <= now - v < REPEAT_BAD_WINDOW}


def _failed_runs(last: Dict[str, Any], now: float) -> List[float]:
    """When the visits of this card in the last REPEAT_BAD_WINDOW failed."""
    return [t for t in last.get("failed_runs", []) if 0 <= now - t < REPEAT_BAD_WINDOW]


def resting_until(data_dir, volume: str, now: Optional[float] = None) -> Optional[float]:
    """Until when unattended jobs leave the card with this volume ID alone (None: they don't)."""
    now = time.time() if now is None else now
    try:
        with _json_state(_cards_dir(data_dir) / "messages") as memory:
            failed = _failed_runs(memory.get(volume) or {}, now)
    except (OSError, ValueError):
        return None
    if len(failed) < FAILING_RUNS:
        return None
    return failed[-1] + REPEAT_BAD_WINDOW


def _conclude_card(card: Card):
    """
    No job is left on this card (its .jobs lock is held exclusively): make sure it is
    unmounted, take all reports, and decide what to tell the user.
    """
    from avcardtool.notifications.base import failure_step
    from avcardtool.notifications.events import build_card_removal_event

    run, device = card.run, card.device
    error = card.unmount_error
    try:
        mounted = [m for m in list_mounts(device) if m.managed]
        if mounted:
            with card_lock(run.data_dir, device, wait=FINAL_LOCK_WAIT):
                # A second round of retries only if the first one was not ours
                error = card.unmount_error or card.unmount()
        else:
            error = None
    except CardBusyError:
        run.log.info(f"{device} is in use by an interactive avcardtool command: no message")
        return None
    except RuntimeError as e:
        error = str(e)

    with card._state() as st:
        reports = st.pop("reports", [])
        crashed = list(st.pop("active", {}).values())
        st.pop("seen", None)
    if not reports and not crashed:
        return None        # another job finishing at the same moment has sent it

    problems = [p for r in reports for p in r["problems"]]
    problems += [f"The {JOB_NAMES.get(c.get('job'), '')} job stopped unexpectedly"
                 + (" while it was writing to the card." if c.get("wrote") else ".") for c in crashed]
    wrote = any(r["wrote"] for r in reports + crashed)
    worked = wrote or any(r["worked"] for r in reports)
    scheduled = all(r["trigger"] == "scheduled" for r in reports + crashed)

    def first(field: str) -> Optional[str]:
        return next((r[field] for r in reports if r.get(field)), None)

    key = first("volume") or device.name
    now = time.time()
    with _json_state(_cards_dir(run.data_dir) / "messages") as memory:
        last = memory.get(key) or {}
        reader = reader_timeouts(device)
        bad_news = bool(problems or error)
        failed = _failed_runs(last, now) + ([now] if bad_news else [])
        if len(failed) == FAILING_RUNS:
            problems.append(f"This card failed {FAILING_RUNS} times within a day. It will be left alone "
                            f"for a day and then tried again; if it keeps failing, replace it")
        last = memory[key] = {**last, "failed_runs": failed}
        steps = {failure_step(p) for p in problems} | ({UNMOUNT_STEP} if error else set())
        recent = _recent_bad(last, now) if bad_news else {}
        new_bad_news = bad_news and not steps <= set(recent)
        if not error:
            if on_system_disk(device) or list_mounts(device):
                return None     # the Pi's own disk, or mounted by the user: not ours to announce
            if media_sequence(device) != card.insert:
                run.log.info(f"{device}: the card is already gone, no message")
                return None
            if scheduled and not wrote and not problems and not last.get("unsafe"):
                return None
            reset = _reader_was_reset(last, reader)
            if not worked and not new_bad_news and _is_repeat(last, bool(problems), now, reset):
                run.log.info(f"{device}: same card again and nothing new was done"
                             f"{' (the reader reset)' if reset else ''}, no message")
                memory[key] = {**last, "last": now, **_reader_record(reader)}
                return None
            if (not worked and not bad_news and last.get("sent") and not last.get("unsafe")
                    and 0 <= now - last["sent"] < REPEAT_BAD_WINDOW):
                # Read again (a reader reset, a re-insert, or a card that failed and then read
                # fine), but nothing was done to it: at an unattended hangar this says nothing
                # new. Once a day at most; after a "do NOT remove", always.
                run.log.info(f"{device}: same card again, nothing was done to it since the last "
                             f"message, no message")
                memory[key] = {**last, "last": now, **_reader_record(reader)}
                return None
        if bad_news and not worked and not new_bad_news:
            run.log.info(f"{device}: same card, same failed steps as messages sent in the last "
                         f"{REPEAT_BAD_WINDOW / 3600:.0f}h and nothing new was done, no message")
            memory[key] = {**last, "last": now, **_reader_record(reader)}
            return None
        if bad_news:
            recent.update(dict.fromkeys(steps, now))

    event = build_card_removal_event(
        device=str(device), avionics=first("avionics"), aircraft=first("aircraft"), label=first("label"),
        size=first("size"), volume_id=first("volume"), done=[d for r in reports for d in r["done"]],
        problems=problems, unmount_error=error, exchanged=bool(error) and card.exchanged)
    return event, key, {"sent": now, "last": now, "problems": bool(problems), "unsafe": bool(error),
                        "bad": recent, "failed_runs": failed, **_reader_record(reader)}
