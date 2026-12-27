Local Zephyr E2E tests
======================

The End-to-End (E2E) test harness runs a ``native_sim`` or Renode Zephyr client
against an isolated local TimescaleDB, Django, Valkey, Celery, and Leshan stack. Each pytest
session creates a ``tmpfs``-backed TimescaleDB container, a unique endpoint name,
dynamically allocated host ports, and an artifact directory, and stops only the
processes and containers it started.

See ``doc/source/developer/setup_and_testing.rst`` for Continuous Integration
(CI) job mapping, ``doc/source/devices/fota.rst`` for the Firmware Over-the-Air
(FOTA) lifecycle, and ``doc/source/reference/leshan_contract.rst`` for the
Leshan contract.

.. note::

   This harness is temporary until flownexus exposes a public device
   Application Programming Interface (API). Currently tests read TimescaleDB and
   post to internal endpoints directly.

Commands
--------

Build prerequisites and run the suites from the repository root::

   make leshan-image
   make build-native_sim
   make test-contract
   make test-e2e

Direct pytest invocation (for example, to filter one test)::

   FLOWNEXUS_RUN_E2E=1 PYTHONPATH=.:server/django \
     uv run --extra test pytest -n 0 --override-ini addopts="" \
     --pyargs devtools.zephyr.e2e.test_scenarios -k <name>

Tier-2 Renode + MCUboot FOTA tests (``test_fota_renode.py``, emulated
``nucleo_h753zi`` inside ``antmicro/renode:latest``)::

   make build-renode
   make test-fota-renode

``make build-renode`` also builds the client with
``CONFIG_FLOWNEXUS_FOTA_SEND_REPORT=n`` for the test that reports Object 5 only
through Observe.

Fast harness unit tests (``test_harness.py``) run under ``make test-unit``
without starting the stack.

Environment overrides:

- ``FLOWNEXUS_ZEPHYR_BINARY``: prebuilt ``native_sim`` binary path.
- ``FLOWNEXUS_ZEPHYR_DTLS_BINARY``: prebuilt ``native_sim`` binary built with
  ``overlay-dtls.conf`` (default ``devtools/zephyr/client/build-dtls``).
- ``FLOWNEXUS_LESHAN_IMAGE``: Leshan image tag to test against.
- ``FLOWNEXUS_E2E_ARTIFACT_ROOT``: directory for retained logs and ``run.json``
  (defaults to pytest's temporary directory; retained on failure).

Harness Architecture
--------------------

- **Producer contract test (``test_contract.py``):** Runs only the Leshan image
  with ``DATA_SENDER_URI`` pointed at a recording sink and checks recorded
  requests against ``contract/leshan/`` (see ``contract/leshan/README.rst``).
- **Scenarios (``test_scenarios.py``):** Uses the ``e2e_context`` fixture,
  drives the device via ``device.shell.command()``, and asserts state through
  ``DjangoApi`` and ``device.logs.wait_for()``.
- **DTLS and mTLS FOTA (``test_dtls.py``):** Runs the DTLS binary with
  ``--pki-set`` against Leshan on ``5684/udp`` through ``UdpRelay``, which
  counts DTLS record types and rebinds its upstream port to test the CID. The
  firmware host is an nginx container (``FirmwareMtlsHost``) with the
  configuration rendered by ``deploy/ansible/tests/render-nginx.yml``.
  Contract scenario ``dtls_registration_and_send`` records the DTLS ingest.
- **Device I/O channels:** The shell runs on its own pseudo terminal (PTY)
  parsed from stdout (``connected to pseudotty: /dev/pts/N``) and logged to
  ``zephyr-shell.log``; firmware logs go to stdout
  (``CONFIG_SHELL_LOG_BACKEND=n``) and are recorded in ``zephyr.log``.
- **FOTA fault injection:** Scenarios drive either ``flownexus fota mode manual``
  (shell-driven ``flownexus fota state|result|report`` transitions) or
  ``flownexus fota mode auto`` (Hypertext Transfer Protocol (HTTP) ``GET``
  through ``FirmwareFaultProxy`` to inject HTTP 500 or mid-stream Transmission
  Control Protocol (TCP) drops).

Fixture Evaluation
------------------

Zephyr's ``pytest-twister-harness`` launches a ``native_sim`` binary and
provides ``dut`` and ``shell`` fixtures, but does not allocate service ports or
supervise Django, Valkey, Celery, or Leshan. This harness retains its own
process transport so it can supervise and correlate the full local stack while
matching upstream prompt and command-echo handling.
