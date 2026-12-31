# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Producer check of the Leshan to Django contract.

Each scenario drives a fresh native_sim device against the Leshan image,
which posts to a recording sink instead of Django. The recorded requests
and command responses must match ``contract/leshan/<kind>/<scenario>.json``.
Set ``FLOWNEXUS_UPDATE_GOLDEN=1`` to re-record the files instead.

A step command is a device shell command, ``sleep <seconds>`` on the host,
or ``http <METHOD> <path> [json]`` against the Leshan command API, as
Django sends it.
"""

from __future__ import annotations

import difflib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import requests

from . import contract
from .harness import ProcessSupervisor, RunConfig, start_zephyr, write_run_metadata
from .stack import LocalStack

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[3]
GOLDEN_DIR = ROOT / "contract/leshan"
START = "flownexus start <endpoint> <server>"
DEVICE = "/api/clients/<endpoint>"
# Query parameters as sensordata.tasks sends them
PARAMS = "?timeout=5&format=CBOR"


@dataclass(frozen=True)
class Scenario:
    description: str
    steps: tuple[tuple[str, ...], ...]
    setup: tuple[str, ...] = (START,)
    kind: str = "ingest"
    # DTLS with the e2e-dtls-1 set of the test PKI; the endpoint must match its CN
    dtls: bool = False


SCENARIOS = {
    "registration_lifecycle": Scenario(
        "Register, update the registration, and deregister.",
        steps=((START,), ("lwm2m update",), ("lwm2m stop",)),
        setup=(),
    ),
    "send_single_resource": Scenario(
        "LwM2M Send of one resource.",
        steps=(("lwm2m write /3303/0/5700 -f 21.5", "lwm2m send /3303/0/5700"),),
    ),
    "send_multiple_resources": Scenario(
        "LwM2M Send of resources from two objects.",
        steps=(
            (
                "lwm2m write /3303/0/5700 -f 17.25",
                "lwm2m write /3304/0/5700 -f 45.5",
                "lwm2m send /3303/0/5700 /3304/0/5700",
            ),
        ),
    ),
    "send_object_instance": Scenario(
        "LwM2M Send of a whole object instance.",
        steps=(("lwm2m send /3303/0",),),
    ),
    "send_cached_timeseries": Scenario(
        "LwM2M Send of cached values, each with its own timestamp. Zephyr stores "
        "timestamps in seconds, and Leshan rejects two values of one path with the "
        "same timestamp, so the writes are more than a second apart.",
        steps=(
            (
                "lwm2m cache /3303/0/5700 4",
                "lwm2m write /3303/0/5700 -f 10.5",
                "sleep 1.1",
                "lwm2m write /3303/0/5700 -f 11.5",
                "sleep 1.1",
                "lwm2m write /3303/0/5700 -f 12.5",
                "lwm2m send /3303/0/5700",
            ),
        ),
    ),
    "send_fota_state": Scenario(
        "LwM2M Send of Firmware Update state (5/0/3).",
        steps=(("flownexus fota state 1",),),
    ),
    "send_fota_state_and_result": Scenario(
        "LwM2M Send of Firmware Update state (5/0/3) and result (5/0/5) together, "
        "first DOWNLOADING+DEFAULT and then IDLE+INTEGRITY_FAILED.",
        steps=(
            ("flownexus fota report 1 0",),
            ("flownexus fota report 0 5",),
        ),
    ),
    "notify_resource": Scenario(
        "Notification of an observed resource after its value changed.",
        steps=(
            (
                f"http POST {DEVICE}/3303/0/5700/observe?timeout=5",
                "lwm2m write /3303/0/5700 -f 22.5",
            ),
        ),
    ),
    "notify_object_instance": Scenario(
        "Notification of the observed Firmware Update object instance (5/0); "
        "Leshan splits the instance into its resources.",
        steps=((f"http POST {DEVICE}/5/0/observe?timeout=5", "lwm2m write /5/0/3 -u8 1"),),
    ),
    "observe_resource": Scenario(
        "Observe of one resource; Leshan answers with the initial value.",
        steps=((f"http POST {DEVICE}/3303/0/5700/observe?timeout=5",),),
        kind="command",
    ),
    "observe_object_instance": Scenario(
        "Observe of the Firmware Update object instance (5/0), as Django requests "
        "it for a FOTA update.",
        steps=((f"http POST {DEVICE}/5/0/observe?timeout=5",),),
        kind="command",
    ),
    "observe_rejected": Scenario(
        "Observe of an object instance that the device does not have; the device answers 4.04.",
        steps=((f"http POST {DEVICE}/3303/9/observe?timeout=5",),),
        kind="command",
    ),
    "cancel_observation": Scenario(
        "List of the active observations before and after a cancel.",
        steps=(
            (
                f"http POST {DEVICE}/3303/0/5700/observe?timeout=5",
                f"http GET {DEVICE}/observations?timeout=5",
                f"http DELETE {DEVICE}/3303/0/5700/observe?timeout=5",
                f"http GET {DEVICE}/observations?timeout=5",
            ),
        ),
        kind="command",
    ),
    "write_attributes": Scenario(
        "Write of notification attributes; null removes an attribute.",
        steps=(
            (
                f"http PUT {DEVICE}/3303/0/5700/attributes?timeout=5 "
                '{"pmin": 10, "pmax": 60, "gt": 25.5, "lt": null, "st": null}',
            ),
        ),
        kind="command",
    ),
    "read_device_object": Scenario(
        "Read of the Device object, as Django requests it after a registration.",
        steps=((f"http GET {DEVICE}/3?timeout=5",),),
        kind="command",
    ),
    "read_firmware_object": Scenario(
        "Read of the Firmware Update object, as Django requests it to reconcile "
        "an ambiguous FOTA command.",
        steps=((f"http GET {DEVICE}/5?timeout=5",),),
        kind="command",
    ),
    "read_object_instance": Scenario(
        "Read of an object instance, as Django requests it for a Read operation.",
        steps=((f"http GET {DEVICE}/3303/0?timeout=5",),),
        kind="command",
    ),
    "read_resource": Scenario(
        "Read of one resource, as Django requests it for a Read operation.",
        steps=((f"http GET {DEVICE}/3303/0/5700?timeout=5",),),
        kind="command",
    ),
    "write_package_uri": Scenario(
        "Write of Firmware Update Package URI (5/0/1).",
        steps=(
            (
                f"http PUT {DEVICE}/5/0/1{PARAMS} "
                '{"id": 1, "kind": "singleResource", '
                '"value": "https://fw.example.invalid/binaries/app.bin", "type": "STRING"}',
            ),
        ),
        kind="command",
    ),
    "execute_fota_update": Scenario(
        "Execute of Firmware Update (5/0/2) after the image is downloaded.",
        steps=(("lwm2m write /5/0/3 -u8 2", f"http POST {DEVICE}/5/0/2{PARAMS}"),),
        kind="command",
    ),
    "execute_timeout_504": Scenario(
        "Execute of Firmware Update (5/0/2) while the device is offline; Leshan times out.",
        steps=(
            (
                "lwm2m pause",
                f"http POST {DEVICE}/5/0/2?timeout=2&format=CBOR",
            ),
        ),
        kind="command",
    ),
    "write_resource": Scenario(
        "Write of a single resource that the device accepts.",
        steps=(
            (
                f"http PUT {DEVICE}/3/0/14{PARAMS} "
                '{"id": 14, "kind": "singleResource", "value": "+02:00", "type": "STRING"}',
            ),
        ),
        kind="command",
    ),
    "write_rejected": Scenario(
        "Write of a read-only resource; the device answers 4.05.",
        steps=(
            (
                f"http PUT {DEVICE}/3/0/0{PARAMS} "
                '{"id": 0, "kind": "singleResource", "value": "Rejected", "type": "STRING"}',
            ),
        ),
        kind="command",
    ),
    "execute_resource": Scenario(
        "Execute of a resource without arguments.",
        steps=((f"http POST {DEVICE}/3/0/4{PARAMS}",),),
        kind="command",
    ),
    "device_timeout": Scenario(
        "Write while the device is offline; Leshan times out.",
        steps=(
            (
                "lwm2m pause",
                f"http PUT {DEVICE}/3/0/14?timeout=2&format=CBOR "
                '{"id": 14, "kind": "singleResource", "value": "+03:00", "type": "STRING"}',
            ),
        ),
        kind="command",
    ),
    "invalid_request": Scenario(
        "Requests Leshan rejects before it contacts the device: an unknown "
        "content format and a resource id that does not match the path.",
        steps=(
            (
                f"http PUT {DEVICE}/3/0/14?timeout=5&format=XML "
                '{"id": 14, "kind": "singleResource", "value": "+02:00", "type": "STRING"}',
                f"http PUT {DEVICE}/3/0/14{PARAMS} "
                '{"id": 15, "kind": "singleResource", "value": "+02:00", "type": "STRING"}',
            ),
        ),
        kind="command",
    ),
    "dtls_registration_and_send": Scenario(
        "Register over DTLS with an X.509 client certificate, send a value, and "
        "deregister; Leshan reports transport_security dtls_x509.",
        steps=(
            (START,),
            ("lwm2m write /3303/0/5700 -f 19.5", "lwm2m send /3303/0/5700"),
            ("lwm2m stop",),
        ),
        setup=(),
        dtls=True,
    ),
    "transport_mismatch": Scenario(
        "Command that requires a DTLS registration while the endpoint is registered in plaintext.",
        steps=((f"http GET {DEVICE}/3?timeout=5&transport=dtls_x509",),),
        kind="command",
    ),
    "unknown_endpoint": Scenario(
        "Command for an endpoint that is not registered.",
        steps=(("http GET /api/clients/urn:imei:unknown/3?timeout=5",),),
        setup=(),
        kind="command",
    ),
}


def _binary(dtls: bool = False) -> Path:
    variable, build = (
        ("FLOWNEXUS_ZEPHYR_DTLS_BINARY", "build-dtls")
        if dtls
        else ("FLOWNEXUS_ZEPHYR_BINARY", "build")
    )
    candidate = os.getenv(variable)
    if candidate:
        return Path(candidate).expanduser().resolve()
    return ROOT / f"devtools/zephyr/client/{build}/zephyr/zephyr.exe"


@pytest.fixture(scope="module")
def leshan(tmp_path_factory: pytest.TempPathFactory):
    if os.getenv("FLOWNEXUS_RUN_E2E") != "1":
        pytest.skip("set FLOWNEXUS_RUN_E2E=1 to run the Leshan contract scenarios")
    artifact_root = Path(
        os.getenv("FLOWNEXUS_E2E_ARTIFACT_ROOT", tmp_path_factory.mktemp("contract"))
    )
    config = RunConfig.create(ROOT, artifact_root)
    write_run_metadata(config)
    sink = contract.RecordingSink()
    stack = LocalStack(config)
    try:
        stack.start_leshan(sink.port)
        yield config, sink
    finally:
        stack.stop()
        sink.close()


def _record(config: RunConfig, sink: contract.RecordingSink, name: str, scenario: Scenario):
    # The shell wraps its echo at 80 columns, so the start command must stay short
    if scenario.dtls:
        endpoint = "e2e-dtls-1"
        server = f"coaps://localhost:{config.leshan_coaps_port}"
    else:
        endpoint = f"{config.endpoint}-{sorted(SCENARIOS).index(name)}"
        server = f"coap://127.0.0.1:{config.leshan_coap_port}"
    leshan_url = f"http://127.0.0.1:{config.leshan_http_port}"
    supervisor = ProcessSupervisor(config.artifact_dir)
    device = None
    try:
        device = start_zephyr(
            supervisor,
            config,
            binary=_binary(scenario.dtls),
            arguments=("--pki-set=e2e-dtls-1",) if scenario.dtls else (),
            name=f"zephyr-{name}",
        )

        def run(commands: tuple[str, ...]) -> list[dict]:
            responses = []
            for command in commands:
                command = command.replace("<endpoint>", endpoint).replace("<server>", server)
                if command.startswith("sleep "):
                    time.sleep(float(command.split()[1]))
                elif command.startswith("http "):
                    _, method, path, *body = command.split(" ", 3)
                    response = requests.request(
                        method, leshan_url + path, data=body[0] if body else None, timeout=30
                    )
                    responses.append(
                        {
                            "status": response.status_code,
                            "body": contract.normalize(response.json(), endpoint),
                        }
                    )
                else:
                    device.shell.command(command)
            return responses

        run(scenario.setup)
        if scenario.setup:
            sink.wait_settled(endpoint, known=0, timeout=config.timeout)
        steps = []
        for commands in scenario.steps:
            known = len(sink.for_endpoint(endpoint))
            responses = run(commands)
            recorded = sink.wait_settled(
                endpoint, known=known, timeout=config.timeout, require=not responses
            )
            step = {
                "device": list(commands),
                "requests": [r.normalized(endpoint) for r in recorded[known:]],
            }
            if responses:
                step["responses"] = responses
            steps.append(step)
    finally:
        if device is not None:
            device.shell.close()
        supervisor.stop_all()
    return {
        "scenario": name,
        "description": scenario.description,
        "setup": list(scenario.setup),
        "steps": steps,
    }


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_leshan_requests_match_golden_file(leshan, name: str) -> None:
    config, sink = leshan
    recorded = _record(config, sink, name, SCENARIOS[name])
    path = GOLDEN_DIR / SCENARIOS[name].kind / f"{name}.json"

    if os.getenv("FLOWNEXUS_UPDATE_GOLDEN") == "1":
        contract.dump(path, recorded)
        return

    assert path.is_file(), f"{path} is missing; record it with FLOWNEXUS_UPDATE_GOLDEN=1"
    expected = contract.load(path)
    if recorded != expected:
        diff = difflib.unified_diff(
            json.dumps(expected, indent=2).splitlines(),
            json.dumps(recorded, indent=2).splitlines(),
            fromfile=str(path.relative_to(ROOT)),
            tofile="recorded",
            lineterm="",
        )
        pytest.fail("Leshan requests differ from the golden file:\n" + "\n".join(diff))
