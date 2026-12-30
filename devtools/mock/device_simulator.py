#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
import http.server
import json
import logging
import math
import os
import random
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)


def device_object(endpoint, version="v0.0.1"):
    """Device object (3) as Leshan returns it for a read of /3."""

    def resource(rid, value):
        return {"kind": "singleResource", "id": rid, "type": "STRING", "value": value}

    imei = endpoint.rsplit(":", 1)[-1]
    resources = [
        resource(0, "Acme Corp"),
        resource(1, "Mock Device"),
        resource(2, imei),
        resource(3, version),
    ]
    return {
        "kind": "obj",
        "id": 3,
        "instances": [{"kind": "instance", "id": 0, "resources": resources}],
    }


def firmware_object(state=0, result=0):
    """Firmware Update object (5) as Leshan returns it for a read of /5."""
    return {
        "kind": "obj",
        "id": 5,
        "instances": [
            {
                "kind": "instance",
                "id": 0,
                "resources": [
                    {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": state},
                    {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": result},
                ],
            }
        ],
    }


def float_resource(value):
    return {"kind": "singleResource", "id": 5700, "type": "FLOAT", "value": value}


class MockLeshanHandler(http.server.BaseHTTPRequestHandler):
    def _answer(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def _observe_target(self, action):
        """Return endpoint and LwM2M path of /api/clients/{ep}/{path}/{action}, else None."""
        parts = urlparse(self.path).path.strip("/").split("/")
        if parts[:2] == ["api", "clients"] and len(parts) in (6, 7) and parts[-1] == action:
            return parts[2], "/" + "/".join(parts[3:-1])
        return None

    def do_DELETE(self):
        target = self._observe_target("observe")
        if target and self.server.mock_backend.cancel_observation(*target):
            self._answer(200, {})
        else:
            self._answer(404, {"error": "no observation"})

    def do_GET(self):
        # Handle /api/clients/{ep}/3 and /5 (Django reads Device and Firmware objects)
        path_parts = urlparse(self.path).path.strip("/").split("/")
        if len(path_parts) == 4 and path_parts[:2] == ["api", "clients"]:
            mock_backend = getattr(self.server, "mock_backend", None)
            ep = path_parts[2]
            if path_parts[3] == "observations":
                observed = sorted(mock_backend.observed.get(ep, ()))
                self._answer(200, {"observations": observed})
                return
            info = mock_backend.fota_states.get(ep, {}) if mock_backend is not None else {}
            if path_parts[3] == "3":
                version = info.get("installed_version", "v0.0.1")
                body = {"status": "CONTENT", "code": "2.05", "content": device_object(ep, version)}
            elif path_parts[3] == "5":
                body = {
                    "status": "CONTENT",
                    "code": "2.05",
                    "content": firmware_object(info.get("state", 0), info.get("result", 0)),
                }
            else:
                body = None
            if body is not None:
                self._answer(200, body)
                return
        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        # Handle /api/clients/{ep}/5/0/1 (Package URI)
        path = urlparse(self.path).path
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length).decode("utf-8")
        if self._observe_target("attributes"):
            self._answer(200, {"status": "CHANGED", "code": "2.04"})  # accepted, but ignored
            return

        print(f"Mock Leshan received PUT: {path}")

        try:
            data = json.loads(post_data)
            path_parts = path.strip("/").split("/")
            print(f"Parsed path parts: {path_parts}")

            if "clients" in path_parts:
                idx = path_parts.index("clients")
                # Expected: .../clients/{ep}/{obj}/{inst}/{res}
                if len(path_parts) >= idx + 5:
                    endpoint = path_parts[idx + 1]
                    obj_id = path_parts[idx + 2]
                    inst_id = path_parts[idx + 3]
                    res_id = path_parts[idx + 4]
                    print(f"Endpoint: {endpoint}, Obj: {obj_id}, Inst: {inst_id}, Res: {res_id}")

                    if obj_id == "5" and res_id == "1":
                        uri = data.get("value")
                        print(f"FOTA Triggered for {endpoint}: {uri}")
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(json.dumps({"status": "SUCCESS"}).encode())
                        # Start FOTA thread
                        mock_backend = getattr(self.server, "mock_backend", None)
                        if mock_backend is None:
                            self.send_response(500)
                            self.end_headers()
                            return
                        target = mock_backend.process_fota if uri else mock_backend.abort_fota
                        args = (endpoint, uri) if uri else (endpoint,)
                        threading.Thread(target=target, args=args).start()
                        return
        except Exception as e:
            print(f"Error in MockLeshanHandler PUT: {e}")

        print(f"Mock Leshan 404 on PUT: {path}")
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if target := self._observe_target("observe"):
            content = self.server.mock_backend.observe(*target)
            if content is None:
                self._answer(502, {"status": "NOT_FOUND", "code": "4.04"})
            else:
                self._answer(200, {"status": "CONTENT", "code": "2.05", "content": content})
            return

        # Handle /api/clients/{ep}/5/0/2 (Execute Update)
        path = urlparse(self.path).path
        print(f"Mock Leshan received POST: {path}")
        path_parts = path.strip("/").split("/")

        try:
            if "clients" in path_parts:
                idx = path_parts.index("clients")
                if len(path_parts) >= idx + 5:
                    endpoint = path_parts[idx + 1]
                    obj_id = path_parts[idx + 2]
                    inst_id = path_parts[idx + 3]
                    res_id = path_parts[idx + 4]
                    print(f"Endpoint: {endpoint}, Obj: {obj_id}, Inst: {inst_id}, Res: {res_id}")

                    if obj_id == "5" and res_id == "2":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(json.dumps({"status": "SUCCESS"}).encode())
                        # Trigger Update execution
                        mock_backend = getattr(self.server, "mock_backend", None)
                        if mock_backend is None:
                            self.send_response(500)
                            self.end_headers()
                            return
                        threading.Thread(target=mock_backend.execute_fota, args=(endpoint,)).start()
                        return
        except Exception as e:
            print(f"Error in MockLeshanHandler POST: {e}")

        print(f"Mock Leshan 404 on POST: {path}")
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        return  # Silence standard logging


class MockBackend:
    def __init__(self, config):
        self.config = config
        self.device_count = int(config.get("device_count", 5))
        self.interval = float(config.get("interval", 5.0))
        self.target_url = config.get("url", "http://localhost:8000/flownexus/ingest")
        self.duration = config.get("duration", 0)  # 0 means infinite
        self.run = config.get("run", True)
        self.endpoints = []
        # start_time is set in start() after registration completes
        self.fota_states = {}  # ep -> current_fota_info
        self.telemetry = {}  # ep -> latest value per object
        self.observed = {}  # ep -> observed paths
        self.enable_leshan_api = config.get("enable_leshan_api", True)
        self.leshan_api_port = config.get("leshan_api_port", 8081)
        token = (
            os.getenv("FLOWNEXUS_LESHAN_TOKEN", "").strip()
            or config.get("leshan_token")
            or "dev-leshan-token"
        )
        self._session = requests.Session()
        self._session.headers["X-Flownexus-Token"] = token

    def _value(self, endpoint, path):
        """Return the value of an observable path as Leshan encodes it, None if unknown."""
        if path == "/5/0":
            info = self.fota_states.get(endpoint, {})
            return firmware_object(info.get("state", 0), info.get("result", 0))["instances"][0]
        for object_id, value in self.telemetry.get(endpoint, {3303: 20.0, 3304: 40.0}).items():
            if path == f"/{object_id}/0/5700":
                return float_resource(value)
            if path == f"/{object_id}/0":
                return {"kind": "instance", "id": 0, "resources": [float_resource(value)]}
        return None

    def observe(self, endpoint, path):
        content = self._value(endpoint, path)
        if content is not None:
            self.observed.setdefault(endpoint, set()).add(path)
        return content

    def cancel_observation(self, endpoint, path):
        observed = self.observed.get(endpoint, set())
        found = path in observed
        observed.discard(path)
        return found

    def _notify(self, endpoint, path):
        """Forward the value of an observed path like the ObservationListener of Leshan."""
        content = self._value(endpoint, path)
        nodes = {path: content}
        if content["kind"] == "instance":
            nodes = {f"{path}/{node['id']}": node for node in content["resources"]}
        payload = {
            "ep": endpoint,
            "transport_security": "dtls_x509",
            "source": "observe",
            "val": [{"null": {"nodes": nodes}}],
        }
        try:
            self._session.post(f"{self.target_url}/resource/timestamped", json=payload, timeout=5)
        except Exception as e:
            logger.error(f"Error sending notification for {endpoint}: {e}")

    def _register_device(self, imei):
        urn = f"urn:imei:{imei}"
        self.observed.pop(urn, None)
        payload = {
            "ep": urn,
            "event": "registered",
            "time": datetime.now(UTC).isoformat(),
            "transport_security": "dtls_x509",
        }

        try:
            response = self._session.post(
                f"{self.target_url}/registration", json=payload, timeout=5
            )
            if response.status_code != 201:
                print(f"Failed to register {urn}: {response.status_code}")
                logger.error(f"Failed to register {urn}: {response.status_code} {response.text}")
                return False

            print(f"Registered device: {urn}")
            logger.info(f"Registered device: {urn}")
            return True

        except Exception as e:
            logger.error(f"Error registering {urn}: {e}")
        return False

    def _send_telemetry(self, imei, tick):
        urn = f"urn:imei:{imei}"
        # Sine wave for temperature (Object 3303, Resource 5700)
        temp = 20 + 5 * math.sin(tick / 10.0 + int(imei) % 10)
        # Random humidity (Object 3304, Resource 5700)
        hum = 40 + 20 * random.random()
        self.telemetry[urn] = {3303: round(temp, 2), 3304: round(hum, 2)}

        # An observed value is reported by a notification only, not also by a Send
        observed = self.observed.get(urn, set()) - {"/5/0"}
        for path in sorted(observed):
            self._notify(urn, path)
        nodes = {
            f"/{object_id}/0/5700": float_resource(value)
            for object_id, value in self.telemetry[urn].items()
            if not observed & {f"/{object_id}/0", f"/{object_id}/0/5700"}
        }
        if not nodes:
            return

        payload = {
            "ep": urn,
            "transport_security": "dtls_x509",
            "val": [{"null": {"nodes": nodes}}],
        }
        try:
            url = f"{self.target_url}/resource/timestamped"
            self._session.post(url, json=payload, timeout=5)
        except Exception as e:
            logger.error(f"Error sending telemetry for {urn}: {e}")

    def report_fota_state(self, endpoint, state):
        self.fota_states.setdefault(endpoint, {})["state"] = state
        payload = {
            "ep": endpoint,
            "obj_id": 5,
            "val": {
                "kind": "singleResource",
                "id": 3,
                "type": "INTEGER",
                "value": str(state),
            },
        }
        url = f"{self.target_url}/resource/single"
        try:
            self._session.post(url, json=payload, timeout=5)
            logger.info(f"Reported FOTA state {state} for {endpoint}")
        except Exception as e:
            logger.error(f"Error reporting FOTA state: {e}")
        if "/5/0" in self.observed.get(endpoint, set()):
            self._notify(endpoint, "/5/0")

    def abort_fota(self, endpoint):
        logger.info(f"Aborting FOTA download for {endpoint}")
        self.fota_states.setdefault(endpoint, {})["download"] = None
        self.report_fota_state(endpoint, 0)  # IDLE

    def process_fota(self, endpoint, uri):
        logger.info(f"Processing FOTA for {endpoint} with URI: {uri}")
        info = self.fota_states.setdefault(endpoint, {})
        download = info["download"] = object()
        time.sleep(11)
        if info["download"] is not download:
            return
        self.report_fota_state(endpoint, 1)  # DOWNLOADING

        # Verify download
        try:
            # Construct absolute URL if it's relative
            base_url = urlparse(self.target_url)
            if uri.startswith("/"):
                download_url = f"{base_url.scheme}://{base_url.netloc}{uri}"
            else:
                download_url = uri

            logger.info(f"Mock downloading from: {download_url}")
            resp = requests.get(download_url, timeout=10)
            if resp.status_code == 200:
                print(f"Download successful, size: {len(resp.content)} bytes")
                # Extract version from filename
                filename = os.path.basename(uri)
                # If the filename contains 'v' and numbers, it's likely the version
                # Otherwise, it might be an arbitrary name.
                # We'll strip common extensions.
                version = filename
                for ext in [".bin", ".exe", ".xlsx", ".zip"]:
                    if version.endswith(ext):
                        version = version[: -len(ext)]

                print(f"Mock device '{endpoint}' parsed version '{version}' from file")
                self.fota_states.setdefault(endpoint, {})["version"] = version
            else:
                logger.error(f"Download failed: {resp.status_code}")
                # We could report a failure result here (5/0/5)
                return
        except Exception as e:
            logger.error(f"FOTA Download error: {e}")
            return

        time.sleep(11)
        if info["download"] is not download:
            return
        self.report_fota_state(endpoint, 2)  # DOWNLOADED

    def execute_fota(self, endpoint):
        print(f"Executing FOTA for {endpoint}")
        time.sleep(11)
        self.report_fota_state(endpoint, 3)  # UPDATING
        time.sleep(11)

        # Simulate reboot, re-registration (triggers GET /3 -> VERIFYING), and 5/0/5=1 confirm
        version = self.fota_states.get(endpoint, {}).get("version", "v1.0.0-mock")
        info = self.fota_states.setdefault(endpoint, {})
        info["installed_version"] = version
        info["state"] = 0
        info["result"] = 0
        self.observed.pop(endpoint, None)
        print(f"Mock device '{endpoint}' rebooting and reporting version: {version}")
        reg_payload = {
            "ep": endpoint,
            "event": "registered",
            "time": datetime.now(UTC).isoformat(),
            "transport_security": "dtls_x509",
        }
        try:
            self._session.post(f"{self.target_url}/registration", json=reg_payload, timeout=5)
            time.sleep(1)
            info["result"] = 1
            confirm_payload = {
                "ep": endpoint,
                "transport_security": "dtls_x509",
                "val": [
                    {
                        "null": {
                            "nodes": {
                                "/5/0/3": {
                                    "kind": "singleResource",
                                    "id": 3,
                                    "type": "INTEGER",
                                    "value": "0",
                                },
                                "/5/0/5": {
                                    "kind": "singleResource",
                                    "id": 5,
                                    "type": "INTEGER",
                                    "value": "1",
                                },
                            }
                        }
                    }
                ],
            }
            self._session.post(
                f"{self.target_url}/resource/timestamped", json=confirm_payload, timeout=5
            )
            if "/5/0" in self.observed.get(endpoint, set()):
                self._notify(endpoint, "/5/0")
            logger.info(f"Reported new version {version} and 5/0/5=1 for {endpoint}")
        except Exception as e:
            logger.error(f"Error reporting FOTA completion: {e}")

    def start(self):
        if not self.run:
            print("Mock backend started, but 'run' is false. Doing nothing.")
            return

        # Start Mock Leshan API
        if self.enable_leshan_api:
            server_address = ("127.0.0.1", self.leshan_api_port)
            try:
                httpd = http.server.HTTPServer(server_address, MockLeshanHandler)
                httpd.mock_backend = self
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                print(f"Mock Leshan API listening on port {self.leshan_api_port}")
            except OSError as e:
                print(
                    f"Warning: Could not start Mock Leshan API on port {self.leshan_api_port}: {e}"
                )

        print(f"\nStarting Mock Simulation: {self.device_count} devices")
        print(f"   Target: {self.target_url}")
        print(f"   Interval: {self.interval}s\n")

        # Register devices
        if self.device_count > 0:
            print("Registering devices...")
        for i in range(self.device_count):
            imei = i + 1
            if self._register_device(imei):
                self.endpoints.append(imei)

        if not self.endpoints:
            # Keep the process alive so run_full_stack does not shut down, and leave
            # seeded endpoints untouched when a scenario uses simulated_count: 0.
            print("No simulated devices active; staying idle (Press Ctrl+C to stop)")
        else:
            print(f"\n{len(self.endpoints)}/{self.device_count} devices registered successfully")
            print(f"Sending telemetry every {self.interval}s (Press Ctrl+C to stop)\n")

        # Start the duration timer now that registration is complete
        self.start_time = time.time()

        tick = 0
        last_status_time = time.time()
        telemetry_count = 0

        try:
            while True:
                if self.duration > 0 and (time.time() - self.start_time) > self.duration:
                    print("\nDuration reached. Stopping simulation.")
                    break

                for imei in self.endpoints:
                    self._send_telemetry(imei, tick)
                    telemetry_count += 1

                if self.endpoints:
                    tick += 1

                # Print status update every 30 seconds
                if time.time() - last_status_time >= 30:
                    print(
                        f"Status: {len(self.endpoints)} devices active | "
                        f"{telemetry_count} telemetry samples sent | "
                        f"Running for {int(time.time() - self.start_time)}s"
                    )
                    telemetry_count = 0
                    last_status_time = time.time()

                time.sleep(self.interval)
        except KeyboardInterrupt:
            print("\n\nSimulation stopped by user.")
            print(f"   Runtime: {int(time.time() - self.start_time)}s")

    def stop(self):
        pass
