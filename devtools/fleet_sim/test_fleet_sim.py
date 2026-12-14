# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the long-running simulated fleet runner."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock

import pytest

from devtools.fleet_sim.config import ConfigError, load_config, parse_config
from devtools.fleet_sim.logs import RotatingLogWriter, create_run_log_dir
from devtools.fleet_sim.runner import (
    REPO_ROOT,
    FleetRunner,
    FleetSimError,
    NativeSimNode,
    RenodeNode,
    run_churn_cycle,
    run_queue_wakeup_step,
    send_native_telemetry,
    send_renode_telemetry,
    sine_sensor_readings,
    validate_prerequisites,
)
from devtools.zephyr.e2e.harness import ManagedProcess, ProcessSupervisor, ShellContract
from devtools.zephyr.e2e.renode import RenodeDevice

FLEET_SIM_DIR = REPO_ROOT / "devtools/fleet_sim"


def test_parse_defaults_and_example_configs() -> None:
    default_cfg = parse_config({})
    assert default_cfg.server_uri == "coap://127.0.0.1:5683"
    assert default_cfg.server_host == "127.0.0.1"
    assert default_cfg.server_port == 5683
    assert default_cfg.is_local_server is True
    assert default_cfg.effective_renode_upstream_host() is None
    assert default_cfg.effective_renode_tcp_ports() == (8000,)
    assert default_cfg.log_max_bytes == 10_485_760
    assert default_cfg.log_backup_count == 2

    demo = load_config(FLEET_SIM_DIR / "demo.yaml")
    assert demo.server_uri == "coap://127.0.0.1:5683"
    assert demo.is_local_server is True
    assert demo.native_sim.endpoint_prefix == "native_sim"
    assert demo.renode.endpoint_prefix == "renode"
    assert demo.renode.initial_firmware == "v1.0.0"

    remote = load_config(FLEET_SIM_DIR / "demo.yaml", target="flownexus")
    assert remote.server_uri == "coap://dashboard.flownexus.org:5683"
    assert remote.is_local_server is False
    assert remote.effective_renode_upstream_host() == "dashboard.flownexus.org"

    with pytest.raises(ConfigError, match="Unknown target"):
        load_config(FLEET_SIM_DIR / "demo.yaml", target="nonexistent")


def test_remote_server_config_resolution() -> None:
    cfg = parse_config(
        {
            "server_uri": "coap://demo.example.com:5683",
            "renode": {"count": 1, "fota_tcp_ports": [80, 443]},
        }
    )
    assert cfg.is_local_server is False
    assert cfg.effective_renode_upstream_host() == "demo.example.com"
    assert cfg.effective_renode_tcp_ports() == (80, 443)

    override = parse_config(
        {
            "server_uri": "coap://127.0.0.1:5683",
            "fota_http_host": "fota.internal",
            "fota_http_port": 8080,
        }
    )
    assert override.effective_renode_upstream_host() == "fota.internal"
    assert override.effective_renode_tcp_ports() == (8080,)


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        ({"server_uri": "http://127.0.0.1:5683"}, "coap://"),
        ({"server_uri": "coap://"}, "hostname"),
        ({"http_port": 70000}, "<= 65535"),
        ({"log_max_bytes": 0}, ">= 1"),
        ({"log_backup_count": -1}, ">= 0"),
        ({"native_sim": {"online_count": -1}}, ">= 0"),
        (
            {"native_sim": {"churn": {"enabled": True, "interval_seconds": 0}}},
            "interval_seconds",
        ),
        ({"renode": {"initial_firmware": "v3.0.0"}}, "'v1.0.0' or 'v2.0.0'"),
        ({"renode": {"runtime": "lxc"}}, "'podman' or 'docker'"),
        ({"renode": {"fota_tcp_ports": "8000"}}, "list"),
        (
            {"native_sim": {"online_count": 0, "queue_count": 0}, "renode": {"count": 0}},
            "At least one device source",
        ),
    ],
)
def test_config_validation_errors(raw: dict, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        parse_config(raw)


def test_load_config_missing_and_invalid_yaml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.yaml")

    bad = tmp_path / "bad.yaml"
    bad.write_text("server_uri: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Failed to parse YAML"):
        load_config(bad)


def test_rotating_log_writer_caps_size_and_rotates(tmp_path: Path) -> None:
    log_path = tmp_path / "node.log"
    with RotatingLogWriter(log_path, max_bytes=20, backup_count=2) as writer:
        writer.write("aaaaabbbbb11111\n")  # 16 bytes
        writer.write("cccccddddd22222\n")  # triggers rotation -> .1 has first line
        writer.write("eeeeefffff33333\n")  # triggers rotation -> .2 has first, .1 has second
        writer.write("ggggghhhhh44444\n")  # triggers rotation -> .2 has second, .1 has third

    assert log_path.read_text(encoding="utf-8") == "ggggghhhhh44444\n"
    assert log_path.with_name("node.log.1").read_text(encoding="utf-8") == "eeeeefffff33333\n"
    assert log_path.with_name("node.log.2").read_text(encoding="utf-8") == "cccccddddd22222\n"
    assert not log_path.with_name("node.log.3").exists()


def test_rotating_log_writer_zero_backups(tmp_path: Path) -> None:
    log_path = tmp_path / "node.log"
    with RotatingLogWriter(log_path, max_bytes=10, backup_count=0) as writer:
        writer.write("12345678\n")
        writer.write("abcdefgh\n")

    assert log_path.read_text(encoding="utf-8") == "abcdefgh\n"
    assert not log_path.with_name("node.log.1").exists()


def test_create_run_log_dir_updates_latest_symlink(tmp_path: Path) -> None:
    first = create_run_log_dir(tmp_path, now=datetime(2026, 12, 14, 21, 0, 0))
    assert first == tmp_path / "20261214-210000"
    assert first.is_dir()
    latest = tmp_path / "latest"
    assert latest.is_symlink()
    assert latest.resolve() == first.resolve()

    second = create_run_log_dir(tmp_path, now=datetime(2026, 12, 14, 21, 0, 5))
    assert second == tmp_path / "20261214-210005"
    assert latest.resolve() == second.resolve()


def test_validate_prerequisites_reports_make_targets(tmp_path: Path) -> None:
    cfg = parse_config(
        {
            "native_sim": {"online_count": 1, "queue_count": 1},
            "renode": {"count": 1},
        }
    )
    with pytest.raises(FleetSimError) as exc_info:
        validate_prerequisites(cfg, repo_root=tmp_path)

    msg = str(exc_info.value)
    assert "make build-native_sim" in msg
    assert "make build-renode" in msg


def test_renode_device_multi_instance_and_upstream_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcuboot = tmp_path / "mcuboot.hex"
    app = tmp_path / "app.signed.hex"
    mcuboot.write_text(":00000001FF\n", encoding="utf-8")
    app.write_text(":00000001FF\n", encoding="utf-8")

    started_cmds: list[tuple[str, list[str]]] = []
    cleanup_calls: list[str] = []
    uart_calls: list[dict] = []

    def fake_cleanup(runtime: str) -> None:
        cleanup_calls.append(runtime)

    def fake_start(self, name: str, command: list[str], *, cwd: Path, env: dict[str, str]):
        started_cmds.append((name, command))
        fake_popen = MagicMock()
        fake_popen.poll.return_value = None
        out: Queue[str] = Queue()
        out.put("TAP_READY")
        return ManagedProcess(name, fake_popen, cwd / f"{name}.log", output=out)

    class FakeUart:
        def __init__(self, port: int, log_path: Path, timeout: float = 30.0, **kwargs) -> None:
            uart_calls.append({"port": port, "log_path": log_path, **kwargs})

        def close(self) -> None:
            return None

    monkeypatch.setattr(RenodeDevice, "_cleanup_stale_containers", staticmethod(fake_cleanup))
    monkeypatch.setattr(ProcessSupervisor, "start", fake_start)
    monkeypatch.setattr("devtools.zephyr.e2e.renode.RenodeUart", FakeUart)
    monkeypatch.setattr("devtools.zephyr.e2e.renode.subprocess.run", MagicMock())

    supervisor = ProcessSupervisor(tmp_path)
    uart_writer = RotatingLogWriter(tmp_path / "renode-fota-01-uart.log", max_bytes=1024)
    device = RenodeDevice(
        supervisor,
        tmp_path,
        mcuboot_hex=mcuboot,
        app_signed_hex=app,
        runtime="podman",
        tcp_forwards=(80, 443),
        udp_forwards=(5683,),
        name="renode-fota-01",
        cleanup_stale=False,
        upstream_host="demo.example.com",
        process_log_name="renode-fota-01-renode",
        uart_log_path=tmp_path / "renode-fota-01-uart.log",
        uart_log_file=uart_writer,
        stage_root=tmp_path / ".stage",
    )
    try:
        assert cleanup_calls == []
        assert len(started_cmds) == 1
        proc_name, cmd = started_cmds[0]
        assert proc_name == "renode-fota-01-renode"
        assert "--add-host" not in cmd
        assert "demo.example.com '80,443' '5683'" in cmd[-1]
        assert uart_calls[0]["log_path"] == tmp_path / "renode-fota-01-uart.log"
        assert uart_calls[0]["log_file"] is uart_writer
    finally:
        device.close()
        uart_writer.close()


def test_renode_uart_watcher_auto_registers_on_boot_and_reboot() -> None:
    cfg = parse_config(
        {"native_sim": {"online_count": 0, "queue_count": 0}, "renode": {"count": 1}}
    )
    runner = FleetRunner(cfg, output=lambda _msg: None)

    uart_lines: Queue[str] = Queue()
    uart_lines.put("*** Booting Zephyr OS ***")
    uart_lines.put("[00:00:01.000] <inf> app_main: Client initialized")
    uart_lines.put("[00:00:02.000] <inf> app_main: Registration complete")
    uart_lines.put("*** Booting Zephyr OS (MCUboot v2.0.0) ***")
    uart_lines.put("[00:00:01.000] <inf> app_main: Client initialized")

    sent_commands: list[str] = []

    class FakeUart:
        def readline(self, *, timeout: float = 0.2) -> str | None:
            if uart_lines.empty():
                if len(sent_commands) >= 2:
                    runner.request_stop()
                time.sleep(0.01)
                return None
            return uart_lines.get()

        def send_command(self, cmd: str) -> None:
            sent_commands.append(cmd)

    fake_device = MagicMock()
    fake_device.uart = FakeUart()
    fake_device.process.poll.return_value = None

    node = RenodeNode(
        endpoint="renode-fota-01",
        index=1,
        device=fake_device,
        watcher=threading.Thread(target=lambda: None),
    )
    runner._watch_renode_uart(node, "coap://192.0.2.2:5683")

    assert node.boot_count == 2
    assert sent_commands == [
        ShellContract.start("renode-fota-01", "coap://192.0.2.2:5683", rng_skip=117),
        ShellContract.start("renode-fota-01", "coap://192.0.2.2:5683", rng_skip=133),
    ]


def test_churn_cycle_rotates_and_respects_stop_event() -> None:
    def make_node(ep: str) -> NativeSimNode:
        device = MagicMock()
        device.process.poll.return_value = None
        return NativeSimNode(endpoint=ep, mode="U", device=device)

    nodes = [make_node("sim-01"), make_node("sim-02"), make_node("sim-03")]
    stop_event = threading.Event()

    offset = run_churn_cycle(
        nodes,
        count=2,
        down_seconds=0.01,
        stop_event=stop_event,
        offset=0,
        log_fn=lambda _msg: None,
    )
    assert offset == 2
    assert [c.args[0] for c in nodes[0].device.shell.command.call_args_list] == [
        ShellContract.net_down(),
        ShellContract.net_up(),
    ]
    assert [c.args[0] for c in nodes[1].device.shell.command.call_args_list] == [
        ShellContract.net_down(),
        ShellContract.net_up(),
    ]
    assert nodes[2].device.shell.command.call_count == 0
    assert all(not n.is_down for n in nodes)

    # Next cycle rotates to sim-03 and sim-01
    offset2 = run_churn_cycle(
        nodes,
        count=2,
        down_seconds=0.01,
        stop_event=stop_event,
        offset=offset,
        log_fn=lambda _msg: None,
    )
    assert offset2 == 1
    assert [c.args[0] for c in nodes[2].device.shell.command.call_args_list] == [
        ShellContract.net_down(),
        ShellContract.net_up(),
    ]


def test_runner_stop_tears_down_all_resources() -> None:
    cfg = parse_config(
        {"native_sim": {"online_count": 1, "queue_count": 0}, "renode": {"count": 1}}
    )
    runner = FleetRunner(cfg, output=lambda _msg: None)

    native_dev = MagicMock()
    native_dev.process.poll.return_value = None
    runner.native_nodes.append(NativeSimNode(endpoint="sim-01", mode="U", device=native_dev))

    renode_dev = MagicMock()
    renode_dev.process.poll.return_value = None
    watcher = threading.Thread(target=lambda: None)
    watcher.start()
    runner.renode_nodes.append(
        RenodeNode(endpoint="renode-01", index=1, device=renode_dev, watcher=watcher)
    )

    supervisor = MagicMock()
    runner.supervisor = supervisor

    runner.stop()
    # Second call is a no-op
    runner.stop()

    native_dev.shell.close.assert_called_once()
    renode_dev.close.assert_called_once()
    supervisor.stop_all.assert_called_once()


def test_resolve_native_server_uri_uses_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = parse_config({"server_uri": "coap://dashboard.flownexus.org:5683"})
    runner = FleetRunner(cfg, output=lambda _msg: None)
    monkeypatch.setattr(
        "devtools.fleet_sim.runner.socket.gethostbyname", lambda _h: "217.154.175.255"
    )

    assert runner._resolve_native_server_uri() == "coap://217.154.175.255:5683"


def test_queue_wakeup_step_targets_only_alive_online_uq_nodes() -> None:
    u_dev = MagicMock()
    u_dev.process.poll.return_value = None
    uq_dev = MagicMock()
    uq_dev.process.poll.return_value = None
    down_uq_dev = MagicMock()
    down_uq_dev.process.poll.return_value = None

    u_node = NativeSimNode(endpoint="native_sim-01", mode="U", device=u_dev)
    uq_node = NativeSimNode(endpoint="native_sim-q01", mode="UQ", device=uq_dev)
    down_uq = NativeSimNode(endpoint="native_sim-q02", mode="UQ", device=down_uq_dev, is_down=True)

    assert run_queue_wakeup_step(u_node, log_fn=lambda _m: None) is False
    assert run_queue_wakeup_step(down_uq, log_fn=lambda _m: None) is False
    assert run_queue_wakeup_step(uq_node, log_fn=lambda _m: None) is True

    u_dev.shell.command.assert_not_called()
    down_uq_dev.shell.command.assert_not_called()
    uq_dev.shell.command.assert_called_once_with(ShellContract.update(), timeout=10.0)


def test_sine_telemetry_sends_for_native_sim_renode_and_queue_wakeup() -> None:
    t1, h1 = sine_sensor_readings(0.0, phase=0.0)
    t2, h2 = sine_sensor_readings(150.0, phase=0.0)
    assert 16.0 <= t1 <= 24.0 and 40.0 <= h1 <= 60.0
    assert t2 > t1

    native_dev = MagicMock()
    native_dev.process.poll.return_value = None
    u_node = NativeSimNode(endpoint="native_sim-01", mode="U", device=native_dev)
    assert send_native_telemetry(u_node, 21.5, 55.0, log_fn=lambda _m: None) is True
    assert [c.args[0] for c in native_dev.shell.command.call_args_list] == [
        ShellContract.write_float("3303/0/5700", 21.5),
        ShellContract.write_float("3304/0/5700", 55.0),
        ShellContract.send("3303/0/5700", "3304/0/5700"),
    ]

    renode_dev = MagicMock()
    renode_dev.process.poll.return_value = None
    r_node = RenodeNode(
        endpoint="renode-01",
        index=1,
        device=renode_dev,
        watcher=threading.Thread(target=lambda: None),
        registered=False,
    )
    assert send_renode_telemetry(r_node, 22.0, 48.0, log_fn=lambda _m: None) is False
    r_node.registered = True
    assert send_renode_telemetry(r_node, 22.0, 48.0, log_fn=lambda _m: None) is True
    assert [c.args[0] for c in renode_dev.uart.send_command.call_args_list] == [
        ShellContract.write_float("3303/0/5700", 22.0),
        ShellContract.write_float("3304/0/5700", 48.0),
        ShellContract.send("3303/0/5700", "3304/0/5700"),
    ]

    uq_dev = MagicMock()
    uq_dev.process.poll.return_value = None
    uq_node = NativeSimNode(endpoint="native_sim-q01", mode="UQ", device=uq_dev)
    assert run_queue_wakeup_step(uq_node, telemetry=(19.25, 52.5), log_fn=lambda _m: None) is True
    assert [c.args[0] for c in uq_dev.shell.command.call_args_list] == [
        ShellContract.update(),
        ShellContract.write_float("3303/0/5700", 19.25),
        ShellContract.write_float("3304/0/5700", 52.5),
        ShellContract.send("3303/0/5700", "3304/0/5700"),
    ]
