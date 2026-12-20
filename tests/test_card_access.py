"""
Card access for the unattended jobs (core/card_access.py): every card is unmounted when no
job needs it, jobs never pull a card from under each other, nothing is written to a card
that is not the one identified, and the last job sends one "safe to remove" email.

Everything runs against conftest's FakeSystem (fake findmnt / udisksctl / lsblk / diskseq)
and temporary directories. Volume IDs and names here are made up.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import click
import pytest

from avcardtool import cli as cli_mod
from avcardtool.core import card_access as ca
from avcardtool.core.config import Config
from avcardtool.firmware import auto as fw_auto
from avcardtool.navdata.garmin.api import (
    Aircraft, AvdbType, DatabaseFile, DatabaseIssueFiles, Device, Issue, Series,
)
from test_firmware import (  # noqa: F401  (fixtures and helpers shared with the firmware tests)
    FakeDetector, cfg_for, fake_env, log_header, make_card, make_g3x_pkg, make_gtn_pkg, release, sd,
)

LOG = logging.getLogger("test.cards")
DEV, DEV2 = "/dev/sdb1", "/dev/sdc1"
VOL, OTHER_VOL = "1234-ABCD", "5678-EF01"


class Mail:
    """Notification manager that records into the fake system's timeline."""

    active = True

    def __init__(self, system, fail=False):
        self.system, self.fail, self.events = system, fail, []
        self.disabled = set()

    def event_enabled(self, event_type):
        return event_type not in self.disabled

    def notify(self, event, force=False):
        self.system.events.append(("mail", event.event_type))
        if self.fail:
            raise OSError("mail server unreachable")
        self.events.append(event)
        return [SimpleNamespace(success=True, backend="fake", message="")]

    def card_mail(self):
        return [e for e in self.events if e.event_type in ("card_safe_to_remove", "card_do_not_remove")]


@pytest.fixture
def sysm(fake_system, monkeypatch):
    monkeypatch.delenv("AVCARDTOOL_TRIGGER", raising=False)
    return fake_system


def card_dir(tmp_path, name="card"):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    return d


def job(tmp_path, mail=None, kind=ca.JOB_NAVDATA, device=None, dry_run=False):
    return ca.CardRun(tmp_path / "data", kind, LOG, Path(device) if device else None, dry_run=dry_run,
                      notifier=(lambda: mail) if mail else None)


def insert_jobs(monkeypatch):
    monkeypatch.setenv("AVCARDTOOL_TRIGGER", "insert")


def last_index(events, item):
    return max(i for i, e in enumerate(events) if e == item)


def first_mail(events):
    return min(i for i, e in enumerate(events) if e[0] == "mail")


# ---------------------------------------------------------------------------
# Every card is unmounted, however the job ends
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ending", ["normal", "skip", "exception", "sys.exit", "SIGTERM"])
def test_already_mounted_card_is_unmounted_however_the_job_ends(tmp_path, sysm, ending):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")      # mounted by udisks before we came
    run = job(tmp_path)

    def body():
        with run:
            card = run.card(DEV, VOL)
            if ending == "skip":
                return                                   # registered, but never used
            with card.access() as access:
                access.inspect()
                if ending == "exception":
                    raise RuntimeError("boom")
                if ending == "sys.exit":
                    sys.exit(3)
                if ending == "SIGTERM":
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(1)

    expected = {"exception": RuntimeError, "sys.exit": SystemExit, "SIGTERM": KeyboardInterrupt}.get(ending)
    if expected:
        with pytest.raises(expected):
            body()
    else:
        body()
    assert not sysm.is_mounted(DEV)
    assert signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.default_int_handler) or \
        callable(signal.getsignal(signal.SIGTERM))       # the handler is put back


def test_sigterm_while_waiting_for_the_card_still_cleans_up(tmp_path, sysm, monkeypatch):
    """systemd stops a job that waits for the lock: it gives up and unmounts what it mounted."""
    monkeypatch.setattr(ca, "LOCK_WAIT", 5)
    monkeypatch.setattr(ca, "FINAL_LOCK_WAIT", 0.2)   # an interactive command holding the card
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    holder = _hold_lock(tmp_path, DEV)
    run = job(tmp_path)
    threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    with pytest.raises(KeyboardInterrupt):
        with run:
            with run.card(DEV, VOL).access():
                pass
    holder.close()
    assert sysm.is_mounted(DEV)        # the lock holder had it: not ours to unmount while it is in use


def _hold_lock(tmp_path, device):
    """Another process's job holding the card: a separate open file with the flock."""
    import fcntl
    path = tmp_path / "data" / "cards" / f"{Path(device).name}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def test_unmount_is_retried_while_busy_never_lazy_or_forced(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    sysm.unmount_busy[DEV] = 3
    with job(tmp_path) as run:
        run.card(DEV, VOL)
    assert not sysm.is_mounted(DEV)
    unmounts = [c for c in sysm.calls if c[:2] == ["udisksctl", "unmount"] or c[0] == "umount"]
    assert len([c for c in unmounts if c[0] == "udisksctl"]) == 4            # 3 busy answers, then done
    for c in unmounts:
        assert not {"-l", "--lazy", "-f", "--force", "--force-unmount"} & set(c), c


def test_card_still_busy_is_reported_and_not_announced_as_safe(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    sysm.unmount_busy[DEV] = 1000
    mail = Mail(sysm)
    issues = []
    with job(tmp_path, mail, device=DEV) as run:
        with run.card(DEV, VOL).access(issues) as access:
            access.inspect()
    assert sysm.is_mounted(DEV)
    assert issues and issues[0][0] == "ERROR" and "busy" in issues[0][1]
    [event] = mail.card_mail()
    assert event.event_type == "card_do_not_remove" and "Do NOT remove" in event.title


# ---------------------------------------------------------------------------
# Jobs at the same time
# ---------------------------------------------------------------------------

def test_two_insert_jobs_send_one_email_from_the_last(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)

    navdata = job(tmp_path, mail, ca.JOB_NAVDATA, DEV)
    navdata.__enter__()
    nav_card = navdata.card(DEV, VOL)
    nav_card.avionics = "G3X Touch"
    with navdata.card(DEV, VOL).access() as access:
        access.inspect()                         # looked at it, now "downloading"

    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs:
        card = logs.card(DEV, VOL)
        with card.access() as access:
            access.inspect()
        card.worked = True
        card.done.append("Flight logs: 1 new flight(s) and 0 other recording(s) read")
    assert mail.card_mail() == []                # the navdata job still needs the card
    assert not sysm.is_mounted(DEV)              # but nothing keeps it mounted meanwhile

    with nav_card.access() as access:
        access.writable()
    nav_card.done.append("Navigation Data 2612 installed")
    navdata.__exit__(None, None, None)

    [event] = mail.card_mail()
    assert event.event_type == "card_safe_to_remove"
    assert "Navigation Data 2612 installed" in event.body and "1 new flight" in event.body
    assert "G3X Touch" in event.title
    assert last_index(sysm.events, ("unmount", DEV, False)) < first_mail(sysm.events)


def test_email_still_comes_when_the_other_job_crashed(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs:
        logs.card(DEV, VOL)                     # the flight-log job is still uploading
        with pytest.raises(ValueError):
            with job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as navdata:
                with navdata.card(DEV, VOL).access() as access:
                    access.writable()
                raise ValueError("bad manifest")
        assert mail.card_mail() == []
        assert not sysm.is_mounted(DEV)
    [event] = mail.card_mail()
    assert "database/firmware job failed: bad manifest" in event.body
    assert event.severity.value == "warning" and "check it before use" in event.title


def test_email_still_comes_when_the_other_job_was_killed(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    navdata = job(tmp_path, mail, ca.JOB_NAVDATA, DEV)
    navdata.__enter__()
    signal.signal(signal.SIGTERM, navdata._old_handler)
    killed = navdata.card(DEV, VOL)
    killed.note_write()
    os.close(killed._jobs_fd)                    # SIGKILL: its locks go with the process
    killed._jobs_fd = None

    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs:
        logs.card(DEV, VOL)
    [event] = mail.card_mail()
    assert "stopped unexpectedly while it was writing to the card" in event.body


def test_daily_run_waits_for_an_insert_job_using_the_card(tmp_path, sysm, monkeypatch):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    started, timeline = threading.Event(), []

    def insert_job():
        with job(tmp_path, kind=ca.JOB_LOGS, device=DEV) as run:
            with run.card(DEV, VOL).access() as access:
                access.inspect()
                started.set()
                time.sleep(0.3)
                timeline.append("insert job done")

    t = threading.Thread(target=insert_job)
    t.start()
    started.wait(5)
    with job(tmp_path) as daily:                 # scheduled: no device
        with daily.card(DEV, VOL).access() as access:
            timeline.append("daily has the card")
            access.writable()
    t.join()
    assert timeline == ["insert job done", "daily has the card"]
    assert sysm.events[:2] == [("mount", DEV, True), ("unmount", DEV, True)]   # never pulled from under it
    assert not sysm.is_mounted(DEV)


def test_a_killed_jobs_lock_is_released(tmp_path):
    code = ("import sys, time; from pathlib import Path; from avcardtool.core.card_access import card_lock\n"
            "with card_lock(sys.argv[1], Path('/dev/sdb1')):\n"
            "    print('locked', flush=True); time.sleep(60)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src")}
    proc = subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "data")], stdout=subprocess.PIPE,
                            text=True, env=env)
    try:
        assert proc.stdout.readline().strip() == "locked"
        with pytest.raises(ca.CardBusyError):
            with ca.card_lock(tmp_path / "data", Path(DEV), wait=0.2):
                pass
        proc.kill()
        proc.wait(10)
        with ca.card_lock(tmp_path / "data", Path(DEV), wait=2):
            pass
    finally:
        proc.kill()
        proc.stdout.close()


def test_release_abandoned_finishes_for_a_killed_job(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    run = job(tmp_path, mail)
    run.__enter__()
    signal.signal(signal.SIGTERM, run._old_handler)
    card = run.card(DEV, VOL)
    access = card.access()
    access.__enter__()
    access.writable()
    os.close(card._jobs_fd)                      # killed: the locks go, the mount stays
    access._lock.__exit__(None, None, None)
    card._jobs_fd, access._lock = None, None
    assert sysm.is_mounted(DEV)

    assert ca.release_abandoned(tmp_path / "data", LOG, notifier=lambda: mail) == 1
    assert not sysm.is_mounted(DEV)
    [event] = mail.card_mail()
    assert "stopped unexpectedly while it was writing" in event.body
    assert ca.release_abandoned(tmp_path / "data", LOG, notifier=lambda: mail) == 0      # once


def test_release_abandoned_leaves_cards_of_live_jobs_alone(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    with job(tmp_path) as run:
        card = run.card(DEV, VOL)
        with card.access() as access:
            access.inspect()
            assert ca.release_abandoned(tmp_path / "data", LOG) == 0
            assert sysm.is_mounted(DEV)


# ---------------------------------------------------------------------------
# Several cards
# ---------------------------------------------------------------------------

def test_busy_or_failing_card_does_not_stop_the_others(tmp_path, fake_env, monkeypatch):
    monkeypatch.setattr(ca, "LOCK_WAIT", 0.3)
    make_g3x_pkg(tmp_path)
    make_gtn_pkg(tmp_path)
    busy, broken, good = (make_card(tmp_path, name=n, log=log_header("9.52")) for n in ("busy", "broken", "good"))
    fake_env.cards = [sd("/dev/sda1", busy, mounted=None), sd("/dev/sdb1", broken, mounted=None),
                      sd("/dev/sdc1", good, mounted=None)]
    fake_env.system.mount_fail["/dev/sdb1"] = ["Error mounting /dev/sdb1: wrong fs type"]
    holder = _hold_lock(tmp_path, "/dev/sda1")
    try:
        issues = fw_auto.run_firmware_auto_update(cfg_for(tmp_path), None, LOG, None)
    finally:
        holder.close()
    assert (good / "Garmin" / "A.GCD").exists()
    assert not (busy / "Garmin").exists() and not (broken / "Garmin").exists()
    text = " ".join(m for _s, m in issues)
    assert "in use by another avcardtool job" in text
    assert not any(fake_env.system.is_mounted(d) for d in ("/dev/sda1", "/dev/sdb1", "/dev/sdc1"))


def test_free_cards_come_first(tmp_path, sysm):
    holder = _hold_lock(tmp_path, DEV)
    cards = [SimpleNamespace(device_path=DEV), SimpleNamespace(device_path=DEV2)]
    with job(tmp_path) as run:
        assert [c.device_path for c in run.free_first(cards)] == [DEV2, DEV]
    holder.close()


# ---------------------------------------------------------------------------
# Writing only to the card that was identified, and not to a damaged one
# ---------------------------------------------------------------------------

def test_card_swapped_under_a_writable_mount_is_neither_written_nor_unmounted(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    issues = []
    with job(tmp_path, mail, device=DEV) as run:
        card = run.card(DEV, VOL)
        with card.access(issues) as access:
            access.writable()
            sysm.swap(DEV, card_dir(tmp_path, "other"), OTHER_VOL)       # pulled and another put in
        with pytest.raises(RuntimeError):
            with card.access(issues) as access:
                access.writable()                 # must not touch it
    assert sysm.is_mounted(DEV)                   # unmounting would write the old card's cache onto it
    assert list((tmp_path / "other").iterdir()) == []
    [event] = mail.card_mail()
    assert event.event_type == "card_do_not_remove"
    assert "reader reset" in event.title and "udisksctl unmount -b /dev/sdb1" in event.body


def test_reader_reset_under_a_read_only_mount_is_simply_unmounted(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    with job(tmp_path) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
            sysm.swap(DEV)
    assert not sysm.is_mounted(DEV)


def test_other_volume_id_than_identified_is_not_written(tmp_path, sysm, monkeypatch):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    monkeypatch.setattr(ca, "mounted_volume_id", lambda target: OTHER_VOL)
    with job(tmp_path) as run:
        card = run.card(DEV, VOL)
        with pytest.raises(ca.StaleCardError, match="volume ID 5678-EF01"):
            with card.access() as access:
                access.writable()
    assert not card.wrote and not sysm.is_mounted(DEV)


def test_mount_the_kernel_made_read_only_is_not_remounted_for_writing(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    with job(tmp_path) as run:
        card = run.card(DEV, VOL)
        card.adopt(card.current_mount())          # seen read-write (e.g. by the killed job before)
        sysm.go_readonly(DEV)                     # filesystem errors
        with pytest.raises(RuntimeError, match="filesystem errors"):
            with card.access() as access:
                access.writable()
    assert ("mount", DEV, False) not in sysm.events
    assert not sysm.is_mounted(DEV)               # read-only: unmounting it is harmless


def test_read_only_from_the_start_is_remounted_for_writing(tmp_path, sysm):
    """udisks (and this tool) mount read-only on purpose: that alone is not damage."""
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="ro")
    with job(tmp_path) as run:
        with run.card(DEV, VOL).access() as access:
            assert access.writable()
    assert ("mount", DEV, False) in sysm.events


def test_filesystem_errors_while_writing_are_reported(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail, issues = Mail(sysm), []
    with job(tmp_path, mail, device=DEV) as run:
        with run.card(DEV, VOL).access(issues) as access:
            access.writable()
            sysm.go_readonly(DEV)
    assert any("may be damaged" in m for _s, m in issues)
    [event] = mail.card_mail()
    assert "may be damaged" in event.body and "Do not fly with it" in event.body


def test_write_protected_card_is_reported(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None, ro_only=True)
    with job(tmp_path) as run:
        with pytest.raises(RuntimeError, match="write-protected or damaged"):
            with run.card(DEV, VOL).access() as access:
                access.writable()
    assert not sysm.is_mounted(DEV)


def test_udisks_timeouts_are_retried_other_errors_are_not(tmp_path, sysm, monkeypatch):
    monkeypatch.setattr(ca, "MOUNT_RETRY_DELAYS", (0, 0))
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    sysm.mount_fail[DEV] = ["Error connecting to the udisks daemon: Timeout was reached",
                            f"Error looking up object for device {DEV}"]
    with job(tmp_path) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
    assert ("mount", DEV, True) in sysm.events

    sysm.events.clear()
    sysm.mount_fail[DEV] = ["Error mounting: wrong fs type", "unused"]
    with job(tmp_path) as run:
        with pytest.raises(RuntimeError, match="wrong fs type"):
            with run.card(DEV, VOL).access() as access:
                access.inspect()
    assert sysm.mount_fail[DEV] == ["unused"]           # one attempt
    assert not any(c[0] == "mount" for c in sysm.calls)  # and never mount(8) as a fallback


def test_a_mount_polkit_refuses_while_it_starts_at_boot_is_retried(tmp_path, sysm, monkeypatch):
    monkeypatch.setattr(ca, "MOUNT_RETRY_DELAYS", (0, 0, 0))
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    refused = ("Error creating textual authentication agent: Error opening current controlling "
               "terminal for the process (`/dev/tty'): No such device or address "
               "(polkit-error-quark, 0)\nError mounting /dev/sdb1: GDBus.Error:org.freedesktop."
               "UDisks2.Error.NotAuthorizedCanObtain: Not authorized to perform operation")
    sysm.mount_fail[DEV] = [refused, refused]
    with job(tmp_path) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
    assert ("mount", DEV, True) in sysm.events


# ---------------------------------------------------------------------------
# The email
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case, expected", [
    ("nothing written", None),
    ("wrote", "card_safe_to_remove"),
    ("busy", "card_do_not_remove"),
    ("problem", "card_safe_to_remove"),
])
def test_daily_run_mails_only_when_it_wrote_failed_or_could_not_unmount(tmp_path, sysm, case, expected):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    if case == "busy":
        sysm.unmount_busy[DEV] = 1000
    mail = Mail(sysm)
    with job(tmp_path, mail) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
            if case == "wrote":
                access.writable()
            if case == "problem":
                access.card.problem("Navigation Data 2613 not installed")
    assert [e.event_type for e in mail.card_mail()] == ([expected] if expected else [])


def test_reader_resets_and_reinserts_repeat_the_email_only_after_work_or_a_day(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])

    def insertion(problem=None, worked=False):
        with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs, job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            logs.card(DEV, VOL)
            card = nav.card(DEV, VOL)
            card.worked = worked
            if problem:
                card.problem(problem)
            with card.access() as access:
                access.inspect()
        sysm.swap(DEV)                            # the next insertion, or a reader reset

    insertion()
    assert len(mail.card_mail()) == 1             # first insertion: always
    now[0] += 60
    insertion()
    now[0] += 60
    insertion()
    assert len(mail.card_mail()) == 1             # resets a minute apart, nothing done: quiet
    now[0] += 60
    insertion(problem="Navigation Data could not be read")
    assert len(mail.card_mail()) == 2             # new bad news is never a repeat
    now[0] += ca.REPEAT_QUIET + 1
    insertion()
    assert len(mail.card_mail()) == 2             # re-inserted, but nothing was done to it: quiet
    now[0] += 60
    insertion(worked=True)
    assert len(mail.card_mail()) == 3             # something was done to the card: announced
    now[0] += ca.REPEAT_BAD_WINDOW + 1
    insertion()
    assert len(mail.card_mail()) == 4             # a day later: announced again


def test_an_untouched_card_is_not_announced_again_within_a_day(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])
    for _ in range(int(ca.REPEAT_MAX // 300) + 2):
        with job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            with nav.card(DEV, VOL).access() as access:
                access.inspect()
        sysm.swap(DEV)
        now[0] += 300
    assert len(mail.card_mail()) == 1             # nothing was ever done to it


def test_a_card_left_in_a_resetting_reader_is_announced_once(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])

    def read(problem=None):
        with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs, job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            logs.card(DEV, VOL)
            card = nav.card(DEV, VOL)
            if problem:
                card.problem(problem)
            with card.access() as access:
                access.inspect()

    read()
    assert len(mail.card_mail()) == 1
    for gap in (25, 18, 27, 22, 10, 20, 600):     # minutes between re-reads, overnight at the end
        sysm.reader_reset(DEV)
        now[0] += gap * 60
        read()
    assert len(mail.card_mail()) == 1             # the card never left the reader: quiet
    sysm.reader_reset(DEV)
    now[0] += 60
    read(problem="The flight logs could not be read")
    assert len(mail.card_mail()) == 2             # bad news still goes out
    sysm.swap(DEV)                                # taken out and put back: no timeouts
    now[0] += ca.REPEAT_QUIET + 1
    read()
    assert len(mail.card_mail()) == 2             # nothing was done to it: quiet
    sysm.swap(DEV)
    now[0] += ca.REPEAT_BAD_WINDOW + 1
    read()
    assert len(mail.card_mail()) == 3             # put back a day later: announced


def test_a_failing_card_left_in_a_resetting_reader_reports_its_problem_once_a_day(tmp_path, sysm, monkeypatch):
    monkeypatch.setattr(ca, "FAILING_RUNS", 1000)    # the jobs keep running here
    # An unattended hangar Pi: the card fails the same way on every reset and nobody can pull it.
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])
    io_error = f"The flight logs could not be read: [Errno 5] Input/output error: '/media/pi/{VOL}/data_log'"

    def read(*problems):
        with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs, job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            logs.card(DEV, VOL)
            card = nav.card(DEV, VOL)
            for problem in problems:
                card.problem(problem)
            with card.access() as access:
                access.inspect()

    read(io_error)
    assert len(mail.card_mail()) == 1
    for gap in (15, 20, 18, 17, 19, 600):         # minutes between re-reads, overnight at the end
        sysm.reader_reset(DEV)
        now[0] += gap * 60
        read(io_error)
    assert len(mail.card_mail()) == 1             # same problem, nothing done: quiet
    sysm.reader_reset(DEV)
    now[0] += 60
    read(io_error, "Firmware step failed for /dev/sdb1")
    assert len(mail.card_mail()) == 2             # a new problem goes out at once
    sysm.reader_reset(DEV)
    now[0] += 60
    read(io_error)
    assert len(mail.card_mail()) == 2             # ...and the earlier one is still known
    now[0] += ca.REPEAT_BAD_WINDOW
    sysm.reader_reset(DEV)
    read(io_error)
    assert len(mail.card_mail()) == 3             # still failing a day later: reminded


def test_a_failing_card_that_fails_in_other_words_each_time_is_reported_once(tmp_path, sysm, monkeypatch):
    monkeypatch.setattr(ca, "FAILING_RUNS", 1000)    # the jobs keep running here
    # As seen on a hangar Pi: one dead card, a different udisks or kernel reason on every reset.
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])
    reasons = [f"[Errno 5] Input/output error: '/media/pi/{VOL}/data_log'",
               "Failed to mount /dev/sdb1: udisksctl: Object /org/freedesktop/UDisks2/block_devices/sdb1 "
               "is not a mountable filesystem.",
               "Failed to mount /dev/sdb1: udisksctl: Error connecting to the udisks daemon: Timeout was reached"]

    def read(*problems):
        with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs, job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            logs.card(DEV, VOL)
            card = nav.card(DEV, VOL)
            for problem in problems:
                card.problem(problem)
            with card.access() as access:
                access.inspect()

    read(f"The flight logs could not be read: {reasons[0]}", "The database/firmware job stopped unexpectedly.")
    for i in range(1, 7):
        sysm.reader_reset(DEV)
        now[0] += 20 * 60
        read(f"The flight logs could not be read: {reasons[i % 3]}")
    assert len(mail.card_mail()) == 1
    sysm.reader_reset(DEV)
    now[0] += 60
    read(f"The flight logs could not be read: {reasons[1]}", "Firmware step failed for /dev/sdb1: busy")
    assert len(mail.card_mail()) == 2             # a step that had not failed before


def test_a_card_that_cannot_be_unmounted_is_not_reported_on_every_reset(tmp_path, sysm, monkeypatch):
    monkeypatch.setattr(ca, "FAILING_RUNS", 1000)    # the jobs keep running here
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    sysm.unmount_busy[DEV] = 10_000
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])
    monkeypatch.setattr(ca, "UNMOUNT_RETRY_DELAYS", ())

    def read():
        with job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            with nav.card(DEV, VOL).access() as access:
                access.inspect()

    for _ in range(4):
        read()
        now[0] += 20 * 60
    assert [e.event_type for e in mail.card_mail()] == ["card_do_not_remove"]
    sysm.unmount_busy[DEV] = 0                    # it comes free: that is news
    read()
    assert [e.event_type for e in mail.card_mail()] == ["card_do_not_remove", "card_safe_to_remove"]


def test_reader_counters_parse_as_hex_and_a_recreated_device_is_not_a_reset():
    assert ca._reader_was_reset({"reader": "b-0:0:0:1", "timeouts": int("0x20", 0)}, ("b-0:0:0:1", 0x21))
    # the block device was recreated: its count starts again lower, which says nothing
    assert not ca._reader_was_reset({"reader": "b-0:0:0:1", "timeouts": 0x78}, ("b-0:0:0:1", 0x2))
    assert not ca._reader_was_reset({}, ("b-0:0:0:1", 5))


def test_a_reset_of_another_reader_does_not_hide_a_reinsert(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    sysm.add(DEV2, card_dir(tmp_path, "other"), uuid=OTHER_VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])

    def read(dev, vol):
        with job(tmp_path, mail, ca.JOB_NAVDATA, dev) as nav:
            with nav.card(dev, vol).access() as access:
                access.inspect()

    read(DEV, VOL)
    sysm.reader_reset(DEV2)                       # the other reader's troubles
    sysm.swap(DEV)
    now[0] += ca.REPEAT_BAD_WINDOW + 1            # past the daily repeat, a re-insert is announced
    read(DEV, VOL)
    assert len(mail.card_mail()) == 2


def test_safe_to_remove_never_suggests_the_card_is_fit_to_fly(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    with job(tmp_path, mail, device=DEV) as run:
        card = run.card(DEV, VOL)
        with card.access() as access:
            access.writable()
        card.done.append("Navigation Data 2612 installed")
    [event] = mail.card_mail()
    assert event.title.startswith("Safe to remove")
    text = (event.title + event.body).lower()
    for claim in ("ready to fly", "fit to fly", "airworthy", "safe to fly", "ready for flight", "verified"):
        assert claim not in text
    assert "only about taking the card out" in text


def test_mail_failure_neither_fails_the_run_nor_delays_the_unmount(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm, fail=True)
    with job(tmp_path, mail, device=DEV) as run:
        with run.card(DEV, VOL).access() as access:
            access.writable()
    assert not sysm.is_mounted(DEV)
    assert last_index(sysm.events, ("unmount", DEV, False)) < first_mail(sysm.events)


def test_no_email_once_the_card_is_gone(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    with job(tmp_path, mail, device=DEV) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
        sysm.swap(DEV)                           # taken out (and the reader is empty or has another)
    assert mail.card_mail() == []


def test_dry_run_leaves_the_mount_and_records_nothing(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted="rw")
    mail = Mail(sysm)
    with job(tmp_path, mail, device=DEV, dry_run=True) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
    assert sysm.is_mounted(DEV) and sysm.events == [] and mail.events == []
    assert not list((tmp_path / "data" / "cards").glob("*.json"))


def test_dry_run_undoes_its_own_read_only_mount(tmp_path, sysm):
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    with job(tmp_path, dry_run=True) as run:
        with run.card(DEV, VOL).access() as access:
            access.inspect()
    assert sysm.events == [("mount", DEV, True), ("unmount", DEV, True)]


def test_system_disk_and_user_mounts_are_never_unmounted(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, Path("/mnt/backup"), uuid=VOL, mounted="rw")      # not below /media: not ours
    mail = Mail(sysm)
    with job(tmp_path, mail, device=DEV) as run:
        run.card(DEV, VOL)
    assert sysm.is_mounted(DEV)
    assert not any(c[:2] == ["udisksctl", "unmount"] for c in sysm.calls)
    assert mail.card_mail() == []


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------

def _ctx(tmp_path, **system):
    cfg = Config(config_path=None)
    cfg.system.data_dir = str(tmp_path / "data")
    for k, v in system.items():
        setattr(cfg.system, k, v)
    return click.Context(cli_mod.cli, obj={"config": cfg})


def test_auto_process_copies_the_logs_then_unmounts_before_processing(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    card = card_dir(tmp_path)
    (card / "data_log").mkdir()
    (card / "data_log" / "log_20261201_120000_TEST.csv").write_text("#airframe_info,x\n")
    (card / "notes.txt").write_text("not a log")
    sysm.add(DEV, card, uuid=VOL, mounted=None)
    mail = Mail(sysm)
    monkeypatch.setattr(cli_mod, "_notification_manager", lambda cfg: mail)
    seen = {}

    def process(ctx, path, service, skip_uploads, force, source=None):
        seen["mounted"] = sysm.is_mounted(DEV)
        seen["files"] = sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_file())
        seen["source"] = source
        return {"flights": 1, "non_flights": 0, "errors": 0, "aircraft": "N-TEST"}

    monkeypatch.setattr(cli_mod, "_process_flight_logs", process)
    ctx = _ctx(tmp_path)
    with ctx:
        cli_mod._auto_process_card(ctx, Path(DEV), (), False, False)
    assert seen == {"mounted": False, "files": ["data_log/log_20261201_120000_TEST.csv"], "source": Path(DEV)}
    assert sysm.events[:2] == [("mount", DEV, True), ("unmount", DEV, True)]
    assert not list((tmp_path / "data" / "cards" / "staging").glob("*/**/*.csv"))      # copies removed
    [event] = mail.card_mail()            # this job was alone on the card (no navdata job started)
    assert "1 new flight" in event.body


def test_auto_process_on_a_directory_never_mounts_or_unmounts(tmp_path, sysm):
    d = card_dir(tmp_path, "logs")
    ctx = _ctx(tmp_path)
    with ctx:
        assert cli_mod._process_flight_logs(ctx, d, (), True, False) == {}
    assert not any(c[0] in ("udisksctl", "umount", "mount") for c in sysm.calls)


# -- navdata auto-update: the daily run with every card unmounted ------------

G3X_TYPE = 0x0A00          # made-up product code


def _aircraft():
    issue = Issue(name="2612", effective_at="2026-12-24T00:00:00Z", invalid_at=None,
                  available_at="2026-12-01T00:00:00Z", critical=False, rev=1)
    series = Series(series_id=9001, region_name="Test", installable_issues=[issue], issues_remaining=1)
    avdb = AvdbType(type_id=1, name="Navigation Data", status="Latest", days_per_cycle=28, series=[series])
    dev = Device(device_id=1, name="G3X Touch", system_id="0", system_id_raw=None, display_serial="0",
                 avdb_status="", avdb_types=[avdb], product_id=G3X_TYPE)
    return Aircraft(unique_id=1, tail_number="N-TEST", name="Test", avdb_status="", devices=[dev])


@pytest.fixture
def daily(tmp_path, fake_env, monkeypatch):
    """A daily navdata + firmware run against fakes for flyGarmin and the cards."""
    system = fake_env.system
    monkeypatch.delenv("AVCARDTOOL_TRIGGER", raising=False)
    make_g3x_pkg(tmp_path)
    make_gtn_pkg(tmp_path)
    mail = Mail(system)
    api = mock.Mock()
    api.list_aircraft.return_value = [_aircraft()]
    api.list_files.return_value = DatabaseIssueFiles(
        issue_type="TAW", total_file_size=4,
        main_files=[DatabaseFile(url="https://example.invalid/nav.bin", file_size=4, destination=None)],
        auxiliary_files=[], removable_paths=[])
    api.peek_taw_database_type.return_value = None
    api.unlock.return_value = {}
    api.download_unlock_files.return_value = []

    def download(db_file, out_dir, progress_callback=None):
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / db_file.file_name
        dest.write_bytes(b"NAV!")
        return dest

    api.download_file.side_effect = download
    installs = []

    @click.command()
    @click.pass_context
    def fake_install(ctx, sd_card, from_dir, yes):
        installs.append({"card": Path(sd_card), "rw": system.is_mounted(DEV) and not system.mounts[DEV]["ro"]})
        (Path(sd_card) / ".navdata_cycles.json").write_text(json.dumps({"cycles": {"Navigation Data": {"issue": "2612"}}}))

    monkeypatch.setattr(cli_mod, "navdata_install", fake_install)
    monkeypatch.setattr("avcardtool.navdata.garmin.auth.GarminAuth.ensure_authenticated", lambda self: True)
    monkeypatch.setattr("avcardtool.navdata.garmin.api.FlyGarminAPI", lambda auth: api)
    monkeypatch.setattr("avcardtool.navdata.sdcard.SDCardDetector", FakeDetector)
    monkeypatch.setattr(cli_mod, "_notification_manager", lambda cfg: mail)
    monkeypatch.setattr(cli_mod, "_prune_navdata_cache", lambda *a, **k: 0)
    card = make_card(tmp_path, log=log_header("9.52"))
    (card / "avionics.txt").write_text("G3X Touch\n")
    fake_env.cards = [sd(DEV, card, volume=VOL, mounted=None)]
    ctx = _ctx(tmp_path)
    ctx.obj["config"].firmware = cfg_for(tmp_path).firmware
    return SimpleNamespace(ctx=ctx, card=card, api=api, mail=mail, installs=installs, system=system)


def _run_daily(d):
    with d.ctx:
        d.ctx.invoke(cli_mod.navdata_auto_update, device=None)


def test_daily_run_mounts_updates_navdata_and_firmware_and_unmounts(daily):
    _run_daily(daily)
    assert daily.installs == [{"card": daily.card, "rw": True}]
    assert (daily.card / "Garmin" / "A.GCD").exists()                   # firmware written too
    assert not daily.system.is_mounted(DEV)
    # look (ro), let go for the download, take it again to write, let go; same for firmware
    assert daily.system.events[:4] == [("mount", DEV, True), ("unmount", DEV, True),
                                       ("mount", DEV, False), ("unmount", DEV, False)]
    assert daily.api.download_file.called
    [event] = daily.mail.card_mail()
    assert event.event_type == "card_safe_to_remove" and "G3X Touch card (N-TEST)" in event.title
    assert "Navigation Data 2612 installed" in event.body and "G3X Touch software 10.00 written" in event.body
    card_mail = daily.system.events.index(("mail", "card_safe_to_remove"))
    assert last_index(daily.system.events, ("unmount", DEV, False)) < card_mail


def test_daily_run_does_not_install_if_the_card_changed_while_downloading(daily):
    def download(db_file, out_dir, progress_callback=None):
        (daily.card / ".navdata_cycles.json").write_text('{"cycles": {"Navigation Data": {"issue": "2611"}}}')
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / db_file.file_name).write_bytes(b"NAV!")
        return out_dir / db_file.file_name

    daily.api.download_file.side_effect = download
    _run_daily(daily)
    assert daily.installs == []
    assert not daily.system.is_mounted(DEV)


def test_daily_run_nothing_is_mounted_during_the_download(daily):
    states = []

    def download(db_file, out_dir, progress_callback=None):
        states.append(daily.system.is_mounted(DEV))
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / db_file.file_name).write_bytes(b"NAV!")
        return out_dir / db_file.file_name

    daily.api.download_file.side_effect = download
    _run_daily(daily)
    assert states == [False]


def test_daily_run_sends_one_message_per_card_with_what_was_done(daily):
    _run_daily(daily)
    types = [e.event_type for e in daily.mail.events]
    assert types.count("card_safe_to_remove") == 1
    assert "navdata_updated" not in types                  # told in the card's message


def test_a_navdata_failure_on_a_card_is_told_in_the_cards_message_only(daily):
    daily.api.download_file.side_effect = OSError("connection reset")
    _run_daily(daily)
    types = [e.event_type for e in daily.mail.events]
    assert "navdata_update_failed" not in types
    [event] = daily.mail.card_mail()
    assert "connection reset" in event.body


def test_without_card_messages_the_job_still_sends_its_own(daily):
    daily.mail.disabled = {"card_safe_to_remove"}
    daily.api.download_file.side_effect = OSError("connection reset")
    _run_daily(daily)
    failed = [e for e in daily.mail.events if e.event_type == "navdata_update_failed"]
    assert failed and "connection reset" in failed[0].body


def test_a_card_that_failed_three_times_in_a_day_is_left_alone_for_a_day(tmp_path, sysm, monkeypatch):
    insert_jobs(monkeypatch)
    sysm.add(DEV, card_dir(tmp_path), uuid=VOL, mounted=None)
    mail = Mail(sysm)
    now = [1_000_000.0]
    monkeypatch.setattr(ca.time, "time", lambda: now[0])
    io_error = f"The flight logs could not be read: [Errno 5] Input/output error: '/media/pi/{VOL}/data_log'"

    def read():
        with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs, job(tmp_path, mail, ca.JOB_NAVDATA, DEV) as nav:
            assert logs.resting(VOL) is None
            logs.card(DEV, VOL)
            card = nav.card(DEV, VOL)
            card.problem(io_error)
            with card.access() as access:
                access.inspect()
        sysm.reader_reset(DEV)
        now[0] += 20 * 60

    read()
    read()
    assert len(mail.card_mail()) == 1                 # the same failure: told once
    read()
    assert len(mail.card_mail()) == 2                 # the third: replace it, left alone for a day
    assert "replace it" in mail.card_mail()[-1].body
    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs:
        assert "left alone until" in logs.resting(VOL)
    monkeypatch.setenv("AVCARDTOOL_TRIGGER", "manual")
    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as typed:
        assert typed.resting(VOL) is None             # a command typed by hand goes ahead
    insert_jobs(monkeypatch)
    now[0] += ca.REPEAT_BAD_WINDOW
    with job(tmp_path, mail, ca.JOB_LOGS, DEV) as logs:
        assert logs.resting(VOL) is None              # a day later it is tried again


def test_daily_run_leaves_a_resting_card_alone(daily, monkeypatch):
    monkeypatch.setattr(ca, "resting_until", lambda data_dir, volume, now=None: time.time() + 3600)
    _run_daily(daily)
    assert daily.installs == []
    assert not any(e[0] == "mount" for e in daily.system.events)
    assert daily.mail.card_mail() == []
