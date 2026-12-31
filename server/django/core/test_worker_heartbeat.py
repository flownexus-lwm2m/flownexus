#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import gevent
import pytest
from celery.concurrency.gevent import Timer

from core import worker_heartbeat
from core.celery import app
from core.worker_heartbeat import HeartbeatFile, heartbeat_path

START_SCRIPT = Path(__file__).resolve().parents[1] / "django_start.sh"


@pytest.fixture(autouse=True)
def heartbeat(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return tmp_path / "flownexus-celery-heartbeat"


def run_healthcheck():
    return subprocess.run(
        ["sh", START_SCRIPT, "worker-healthcheck"], capture_output=True, text=True, check=False
    )


def set_age(path, seconds):
    modified = time.time() - seconds
    os.utime(path, (modified, modified))


def test_default_path_is_under_tmp(monkeypatch):
    monkeypatch.delenv("TMPDIR")
    assert heartbeat_path() == Path("/tmp/flownexus-celery-heartbeat")


def test_only_the_worker_blueprint_has_the_step(heartbeat):
    assert HeartbeatFile in app.steps["worker"]
    assert HeartbeatFile not in app.steps["consumer"]
    assert not heartbeat.exists()


def test_gevent_timer_keeps_refreshing_the_file(heartbeat, monkeypatch):
    monkeypatch.setattr(worker_heartbeat, "HEARTBEAT_INTERVAL_SECONDS", 0.02)
    worker = SimpleNamespace(timer=Timer())
    try:
        HeartbeatFile(worker).start(worker)
        assert heartbeat.exists()
        for _ in range(3):
            set_age(heartbeat, 1000)
            with gevent.Timeout(5):
                while time.time() - heartbeat.stat().st_mtime > 500:
                    gevent.sleep(0.01)
    finally:
        worker.timer.clear()


def test_interval_leaves_room_for_missed_beats():
    limit = int(re.search(r"^worker_heartbeat_max_age=(\d+)$", START_SCRIPT.read_text(), re.M)[1])
    assert worker_heartbeat.HEARTBEAT_INTERVAL_SECONDS * 5 <= limit


def test_unwritable_path_does_not_stop_the_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "missing"))
    worker = SimpleNamespace(timer=Timer())
    try:
        HeartbeatFile(worker).start(worker)
    finally:
        worker.timer.clear()


@pytest.mark.parametrize("age", [0, 100])
def test_healthcheck_passes_for_a_fresh_file(heartbeat, age):
    heartbeat.touch()
    set_age(heartbeat, age)
    result = run_healthcheck()
    assert result.returncode == 0, result.stderr


def test_healthcheck_fails_for_a_stale_file(heartbeat):
    heartbeat.touch()
    set_age(heartbeat, 125)
    result = run_healthcheck()
    assert result.returncode == 1
    assert "limit 120s" in result.stderr


def test_healthcheck_fails_for_a_missing_file():
    assert run_healthcheck().returncode == 1


def test_healthcheck_starts_no_python_or_celery(heartbeat, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("python", "python3", "celery"):
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\ntouch {tmp_path}/called\n")
        stub.chmod(0o755)
    heartbeat.touch()
    result = subprocess.run(
        ["sh", START_SCRIPT, "worker-healthcheck"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode == 0
    assert not (tmp_path / "called").exists()


def test_worker_start_removes_a_stale_file(heartbeat, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("python", "celery"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    heartbeat.touch()
    subprocess.run(
        ["sh", START_SCRIPT, "worker"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        check=True,
    )
    assert not heartbeat.exists()
