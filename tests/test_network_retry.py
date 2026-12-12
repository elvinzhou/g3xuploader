"""
A card read before the network is up: auto-process waits for DNS, and uploads
that still fail for lack of network are retried the next time the card is read.
"""

import json
import shutil
import socket
from pathlib import Path
from unittest import mock

import pytest
import requests
from click.testing import CliRunner

from avcardtool.cli import cli
from avcardtool.core import ProcessedFilesDatabase, hash_file
from avcardtool.core.network import wait_for_hosts
from avcardtool.flight_data.base.uploader import is_network_error, network_failure

SAMPLE_FLIGHT = Path(__file__).parent / "test_data" / "sample_flight.csv"
LOG_NAME = "log_20260327_152821_KOAK.csv"


# ---------------------------------------------------------------------------
# wait_for_hosts
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_wait_returns_once_hosts_resolve(monkeypatch):
    attempts = []

    def getaddrinfo(host, *a, **k):
        attempts.append(host)
        if len(attempts) < 3:
            raise socket.gaierror(-3, "Temporary failure in name resolution")
        return [None]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    clock = FakeClock()
    assert wait_for_hosts(["www.flysto.net"], 60, interval=5, sleep=clock.sleep, clock=clock)
    assert len(attempts) == 3
    assert clock.now == 10


def test_wait_gives_up_after_timeout(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", mock.Mock(side_effect=socket.gaierror(-3, "no")))
    clock = FakeClock()
    assert not wait_for_hosts(["www.flysto.net"], 12, interval=5, sleep=clock.sleep, clock=clock)
    assert clock.now == 12


def test_wait_without_hosts_is_immediate(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", mock.Mock(side_effect=AssertionError("resolved")))
    assert wait_for_hosts([], 60)


# ---------------------------------------------------------------------------
# Network errors vs. refusals
# ---------------------------------------------------------------------------

def test_network_errors_are_retryable():
    dns = requests.exceptions.ConnectionError("Failed to resolve 'www.flysto.net'")
    assert is_network_error(dns)
    assert is_network_error(requests.exceptions.Timeout())
    assert not is_network_error(ValueError("bad file"))

    result = network_failure("FlySto", dns)
    assert not result.success and result.retry
    assert result.message.startswith("Network unavailable (will retry)")
    assert not network_failure("FlySto", ValueError("bad file")).retry


def test_processed_db_keeps_earlier_results_on_retry(tmp_path):
    db = ProcessedFilesDatabase(tmp_path / "processed_files.json")
    db.mark_processed("h", SAMPLE_FLIGHT, "N1", True, {
        "flysto": {"success": False, "message": "net", "retry": True},
        "cloudahoy": {"success": True, "message": "ok"},
        "other": {"success": False, "message": "HTTP 400"},
    })
    assert db.services_to_retry("h") == ["flysto"]

    db.mark_processed("h", SAMPLE_FLIGHT, "N1", True, {"flysto": {"success": True, "message": "ok"}})
    uploads = db.get_record("h")["uploads"]
    assert uploads["flysto"]["success"] and uploads["cloudahoy"]["success"]
    assert db.services_to_retry("h") == []


# ---------------------------------------------------------------------------
# auto-process end to end
# ---------------------------------------------------------------------------

@pytest.fixture
def setup(tmp_path):
    card = tmp_path / "card" / "data_log"
    card.mkdir(parents=True)
    shutil.copy(SAMPLE_FLIGHT, card / LOG_NAME)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    # An existing database: not a first run, so the log is uploaded
    ProcessedFilesDatabase(data_dir / "processed_files.json").mark_processed(
        "unrelated", SAMPLE_FLIGHT, "N1", False)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        "flight_data": {"uploaders": {
            "flysto": {"enabled": True, "api_token": "tok", "check_duplicates": False},
        }},
        "system": {
            "data_dir": str(data_dir),
            "log_file": str(tmp_path / "avcardtool.log"),
            "network_wait_seconds": 0,
        },
    }))
    db = lambda: ProcessedFilesDatabase(data_dir / "processed_files.json")
    return tmp_path / "card", cfg_path, db, hash_file(card / LOG_NAME)


def _run(card, cfg_path):
    return CliRunner().invoke(cli, ["--config", str(cfg_path), "auto-process", str(card)])


OFFLINE = [
    mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(-3, "Temporary failure in name resolution")),
    mock.patch("requests.post", side_effect=requests.exceptions.ConnectionError(
        "Failed to resolve 'www.flysto.net' ([Errno -3] Temporary failure in name resolution)")),
]


def test_upload_failed_for_lack_of_network_is_retried_next_time(setup):
    card, cfg_path, db, file_hash = setup

    with OFFLINE[0], OFFLINE[1]:
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "Waiting up to 0s for the network (www.flysto.net)" in result.output
    assert "will be retried" in result.output
    assert db().get_record(file_hash)["uploads"]["flysto"]["retry"] is True

    ok = mock.Mock(status_code=200, text="")
    with mock.patch("socket.getaddrinfo", return_value=[None]), \
            mock.patch("requests.post", return_value=ok) as post:
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "Retrying upload(s) that failed for lack of network: flysto" in result.output
    assert "✓ flysto" in result.output
    assert post.call_count == 1
    assert db().get_record(file_hash)["uploads"]["flysto"]["success"] is True

    # Done: the third read sends nothing
    with mock.patch("requests.post", side_effect=AssertionError("uploaded again")):
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "Already processed (skipped)" in result.output


def test_flysto_skip_is_recorded_separately(setup):
    card, cfg_path, db, file_hash = setup
    cfg = json.loads(cfg_path.read_text())
    cfg["flight_data"]["uploaders"]["flysto"]["check_duplicates"] = True
    cfg_path.write_text(json.dumps(cfg))

    logs = mock.Mock(status_code=200)
    logs.json.return_value = {"logs": [{"id": "x", "url": "u", "takeoffs": [{"time": "2099-01-01T10:00:00Z"}]}]}
    with mock.patch("socket.getaddrinfo", return_value=[None]), \
            mock.patch("requests.get", return_value=logs), \
            mock.patch("requests.post", side_effect=AssertionError("uploaded a duplicate")):
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "⊙ flysto: Skipped" in result.output
    assert "Uploads successful: 0" in result.output
    assert "Uploads skipped (already there): 1" in result.output
    record = db().get_record(file_hash)["uploads"]["flysto"]
    assert record["success"] and record["skipped"]


def test_flysto_check_offline_holds_upload_until_next_read(setup):
    card, cfg_path, db, file_hash = setup
    cfg = json.loads(cfg_path.read_text())
    cfg["flight_data"]["uploaders"]["flysto"]["check_duplicates"] = True
    cfg_path.write_text(json.dumps(cfg))

    offline = requests.exceptions.ConnectionError("Failed to resolve 'www.flysto.net'")
    with OFFLINE[0], mock.patch("requests.get", side_effect=offline), \
            mock.patch("requests.post", side_effect=AssertionError("uploaded without checking")):
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "could not check FlySto" in result.output
    assert db().get_record(file_hash)["uploads"]["flysto"]["retry"] is True

    # Next read, online: FlySto already has it, so it is skipped, not sent
    logs = mock.Mock(status_code=200)
    logs.json.return_value = {"logs": [{"id": "x", "url": "u", "takeoffs": [{"time": "2099-01-01T10:00:00Z"}]}]}
    with mock.patch("socket.getaddrinfo", return_value=[None]), \
            mock.patch("requests.get", return_value=logs), \
            mock.patch("requests.post", side_effect=AssertionError("uploaded a duplicate")):
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "Retrying upload(s)" in result.output
    record = db().get_record(file_hash)["uploads"]["flysto"]
    assert record["skipped"] and "retry" not in record


def test_upload_refused_by_service_is_not_retried(setup):
    card, cfg_path, db, file_hash = setup

    refused = mock.Mock(status_code=400, text="bad log")
    with mock.patch("socket.getaddrinfo", return_value=[None]), \
            mock.patch("requests.post", return_value=refused):
        result = _run(card, cfg_path)
    assert result.exit_code == 0, result.output
    assert "Waiting" not in result.output
    assert "retry" not in db().get_record(file_hash)["uploads"]["flysto"]

    with mock.patch("requests.post", side_effect=AssertionError("uploaded again")):
        result = _run(card, cfg_path)
    assert "Already processed (skipped)" in result.output
