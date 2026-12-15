"""Pytest configuration and fixtures"""

import smtplib
import subprocess
from types import SimpleNamespace

import pytest
from pathlib import Path

# Commands that look at or change real cards. The suite also runs on machines with
# avionics cards inserted, so no test may reach them: tests that need an answer patch
# subprocess.run themselves; everything else sees "no such device / not mounted".
CARD_COMMANDS = {"udisksctl", "mount", "umount", "findmnt", "lsblk", "blkid", "systemctl",
                 "udevadm", "sudo"}


@pytest.fixture(autouse=True)
def no_real_cards_or_mail(monkeypatch, tmp_path_factory):
    real_run, real_popen = subprocess.run, subprocess.Popen

    def program(cmd):
        return Path(str(cmd[0] if isinstance(cmd, (list, tuple)) else cmd.split()[0])).name

    def run(cmd, *a, **kw):
        if program(cmd) in CARD_COMMANDS:
            return SimpleNamespace(returncode=1, stdout="", stderr="blocked by tests/conftest.py")
        return real_run(cmd, *a, **kw)

    class Popen(real_popen):
        def __init__(self, cmd, *a, **kw):
            assert program(cmd) not in CARD_COMMANDS, f"test tried to run {cmd}"
            super().__init__(cmd, *a, **kw)

    def no_mail(*a, **kw):
        raise OSError("tests must not send mail")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Popen)
    monkeypatch.setattr(smtplib, "SMTP", no_mail)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_mail)
    from avcardtool.notifications.backends.ntfy import NtfyBackend
    monkeypatch.setattr(NtfyBackend, "_post", no_mail)
    # Default config/data paths come from $HOME
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    # Config's search list is built at import, with the real home and /etc/avcardtool: a
    # machine with avcardtool installed would otherwise feed its own config to the tests.
    from avcardtool.core.config import Config
    monkeypatch.setattr(Config, "DEFAULT_CONFIG_PATHS", [home / ".config" / "avcardtool" / "config.json"])


@pytest.fixture
def tmp_downloads(tmp_path):
    """Create a temporary downloads directory"""
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    return downloads


@pytest.fixture
def mock_sdcard(tmp_path):
    """Create a mock SD card mount point"""
    sdcard = tmp_path / "sdcard"
    sdcard.mkdir()
    return sdcard


class FakeSystem:
    """
    Stands in for findmnt, udisksctl and lsblk (and the kernel's diskseq), so tests drive
    the real mount and unmount code against temporary directories. A "mount" of a card is
    its directory; unmounting only forgets the mount, the files stay for the test to read.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.devices = {}       # device -> dict(dir, uuid, label, size, ro_only, seq)
        self.mounts = {}        # device -> dict(target, ro)
        self.calls = []         # every command, as a list
        self.unmount_busy = {}  # device -> number of "target is busy" answers still to give
        self.mount_fail = {}    # device -> list of stderr texts for the next mount attempts
        self.events = []        # ("mount"|"unmount", device, ro)
        self.next_id = 100      # kernel mount IDs

    # -- setting up ------------------------------------------------------------
    def add(self, device, card_dir, uuid="ABCD-1234", mounted=None, label="", ro_only=False):
        """mounted: None, "ro" or "rw" (as found at the start)."""
        self.devices[device] = dict(dir=Path(card_dir), uuid=uuid, label=label, size="8G",
                                    ro_only=ro_only, seq=1, timeouts=0)
        if mounted:
            self.mounts[device] = dict(target=str(card_dir), ro=mounted == "ro", id=self._id())
        return device

    def swap(self, device, card_dir=None, uuid=None):
        """Another card (or a reader reset): the kernel gives the disk a new diskseq."""
        d = self.devices[device]
        d["seq"] += 1
        if card_dir is not None:
            d["dir"] = Path(card_dir)
        if uuid is not None:
            d["uuid"] = uuid

    def reader_reset(self, device):
        """The reader timed out on the card and reset: a new diskseq, and a higher timeout count."""
        self.devices[device]["timeouts"] += 1
        self.swap(device)

    def go_readonly(self, device):
        """The kernel remounted it read-only after filesystem errors."""
        self.mounts[device]["ro"] = True

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def is_mounted(self, device) -> bool:
        return device in self.mounts

    # -- the commands ------------------------------------------------------------
    def _ok(self, out=""):
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def _fail(self, err):
        return SimpleNamespace(returncode=1, stdout="", stderr=err)

    def run(self, cmd, *a, **kw):
        import json as _json
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        prog = Path(cmd[0]).name
        if prog == "findmnt":
            rows = [(dev, m) for dev, m in self.mounts.items()]
            if "-J" in cmd:
                if "-S" in cmd:
                    rows = [(d, m) for d, m in rows if d == cmd[cmd.index("-S") + 1]]
                fs = [{"target": m["target"], "source": d, "id": m["id"],
                       "options": "ro,relatime" if m["ro"] else "rw,relatime"} for d, m in rows]
                return self._ok(_json.dumps({"filesystems": fs}))
            if "--mountpoint" in cmd:
                target = cmd[cmd.index("--mountpoint") + 1]
                hit = [d for d, m in rows if m["target"] == target]
                return self._ok(hit[0] + "\n") if hit else self._fail("")
            col = cmd[cmd.index("-o") + 1]
            dev = cmd[-1]
            m = self.mounts.get(dev)
            if m is None:
                return self._fail("")
            return self._ok((m["target"] if col == "TARGET" else
                             ("ro,relatime" if m["ro"] else "rw,relatime")) + "\n")
        if prog == "udisksctl":
            dev = cmd[cmd.index("--block-device") + 1]
            if cmd[1] == "mount":
                if self.mount_fail.get(dev):
                    return self._fail(self.mount_fail[dev].pop(0))
                if dev in self.mounts:
                    return self._fail(f"Error mounting {dev}: GDBus.Error:org.freedesktop.UDisks2.Error."
                                      f"AlreadyMounted: Device {dev} is already mounted")
                d = self.devices.get(dev)
                if d is None:
                    return self._fail(f"Error looking up object for device {dev}")
                ro = "ro" in cmd or d["ro_only"]
                self.mounts[dev] = dict(target=str(d["dir"]), ro=ro, id=self._id())
                self.events.append(("mount", dev, ro))
                return self._ok(f"Mounted {dev} at {d['dir']}\n")
            if cmd[1] == "unmount":
                if dev not in self.mounts:
                    return self._fail(f"Error unmounting {dev}: not mounted")
                if self.unmount_busy.get(dev):
                    self.unmount_busy[dev] -= 1
                    return self._fail(f"Error unmounting {dev}: target is busy")
                self.events.append(("unmount", dev, self.mounts.pop(dev)["ro"]))
                return self._ok()
        if prog == "lsblk" and "-d" in cmd:
            d = self.devices.get(cmd[-1])
            if d is None:
                return self._fail("not a block device")
            return self._ok(_json.dumps({"blockdevices": [
                {"label": d["label"] or None, "size": d["size"], "uuid": d["uuid"]}]}))
        if prog in ("mount", "umount"):
            return self._fail(f"{prog}: only root can do that")
        return self.passthrough(cmd, *a, **kw)      # conftest's guard: real for harmless commands

    def sequence(self, device):
        d = self.devices.get(str(device))
        return f"boot-{d['seq']}" if d else None

    def reader_timeouts(self, device):
        d = self.devices.get(str(device))
        return (f"boot-{Path(str(device)).name}", d["timeouts"]) if d else None


@pytest.fixture
def fake_system(monkeypatch, tmp_path):
    from avcardtool.core import card_access
    system = FakeSystem(tmp_path)
    system.passthrough = subprocess.run
    monkeypatch.setattr(subprocess, "run", system.run)
    # Tests mount in tmp_path; the real code only unmounts below /media and /run/media.
    monkeypatch.setattr(card_access, "MANAGED_ROOTS", ("/media/", "/run/media/", f"{tmp_path}/"))
    monkeypatch.setattr(card_access, "media_sequence", system.sequence)
    monkeypatch.setattr(card_access, "reader_timeouts", system.reader_timeouts)
    monkeypatch.setattr(card_access, "UNMOUNT_RETRY_DELAYS", (0, 0, 0, 0))
    monkeypatch.setattr(card_access, "PARTNER_WAIT", 0.2)
    return system


@pytest.fixture(autouse=True)
def network_is_up(monkeypatch):
    """The navdata job waits for Garmin's hosts to resolve; tests must not depend on real DNS."""
    import avcardtool.cli
    monkeypatch.setattr(avcardtool.cli, "_wait_for_garmin", lambda cfg, log: True)
