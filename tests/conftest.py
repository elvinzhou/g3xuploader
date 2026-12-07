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
    # Default config/data paths come from $HOME
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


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
