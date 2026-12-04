Local Zephyr E2E tests
======================

The end-to-end (E2E) tests run a native_sim binary against a local Django,
Redis, Celery, and Leshan stack. Each pytest session gets a temporary SQLite
database, a unique endpoint, dynamically selected host ports, and an artifact
directory. The harness stops only processes and containers created by that
session.

.. note::

   This harness is temporary. flownexus has no public device API yet, so
   the tests read SQLite and post to the ingest API directly. When the API
   exists, replace ``stack.py`` with ``server/compose.yml`` and the PTY
   transport with ``pytest-twister-harness``, and use only the API in the
   tests. See plan P-006 in ``flownexus_meta``.

Prerequisites
-------------

Build the local Leshan image and the Zephyr binary before running the suite::

    podman-compose -f server/compose.yml build leshan
    make build-sim

Run the E2E scenarios from the repository root with ``make test-e2e``, and
the gateway contract check with ``make test-contract``. Both build the
binary and run pytest with ``FLOWNEXUS_RUN_E2E=1``, for example::

    FLOWNEXUS_RUN_E2E=1 PYTHONPATH=.:server/django \
      uv run --extra test pytest -n 0 --override-ini addopts="" \
      --pyargs devtools.zephyr.e2e.test_scenarios

``test_harness.py`` holds fast tests of the harness itself; ``make
test-unit`` runs them without the stack.

Set ``FLOWNEXUS_ZEPHYR_BINARY`` when the binary is outside the default build
path. The session writes logs and ``run.json`` below
``devtools/zephyr/e2e-artifacts`` when that directory is configured with
``FLOWNEXUS_E2E_ARTIFACT_ROOT``. The default pytest temporary directory is
used otherwise. Artifacts are retained after failures.

Continuous Integration (CI) runs all test tiers through
``.github/workflows/ci.yml`` (read-only) and ``.github/workflows/release.yml``:

- ``checks`` runs ``make test-unit`` (including ``test_harness.py``), ruff,
  gitlint on pull requests, the documentation build, and deployment lint.
- ``zephyr-build`` builds ``native_sim`` in ``ci-base``, runs checkpatch and
  twister tests, and (when ``run_renode`` is enabled) builds the signed
  ``nucleo_h753zi`` MCUboot images.
- ``system-test`` builds the Leshan, Django, and Redis images once, runs
  ``make test-contract``, ``make image-smoke-test``, and ``make test-e2e``,
  and (when ``run_renode`` is enabled) runs ``make test-fota-renode``. The E2E
  scenarios run Django from source; the smoke test covers the Django image.
- On ``v*`` tag pushes, ``release.yml`` calls ``ci.yml`` with
  ``run_renode: true`` and publishes all three images to GHCR only after all
  ``ci.yml`` jobs pass.

To add a scenario, use the ``e2e_context`` fixture, drive the device with
``device.shell.command()`` and check the result with ``DjangoApi`` or
``device.logs.wait_for()``.

``test_contract.py`` is the producer check of the gateway contract. It runs
only the Leshan image, points ``DATA_SENDER_URI`` at a recording sink, and
compares the recorded requests with the golden files in ``contract/gateway``.
See ``contract/gateway/README.rst``.

``test_write_rejected_by_device_fails_operation`` writes the read-only
``3/0/0`` and expects the operation to end as ``FAILED``.

Device I/O
----------

The harness keeps the two output channels of the native_sim binary apart:

- **Shell:** runs on its own pseudo terminal (PTY). The harness reads the
  ``connected to pseudotty: /dev/pts/N`` line from stdout and opens the PTY.
  ``device.shell.command()`` returns only the response lines and raises an
  error on shell errors. ``zephyr-shell.log`` keeps the transcript.
- **Logs:** go to stdout (``CONFIG_SHELL_LOG_BACKEND=n``).
  ``zephyr.log`` keeps them, and ``device.logs.wait_for()`` matches them.

The scenarios drive the device with the Zephyr ``lwm2m`` shell and the
``flownexus`` application shell::

    flownexus start urn:imei:e2e-... coap://127.0.0.1:<coap-port>
    lwm2m write /3303/0/5700 -f 17.25
    lwm2m send /3303/0/5700 /3304/0/5700
    lwm2m update

The operation scenario seeds Device ``3/0/14`` (``utc_offset``) in Django,
queues a write operation and triggers a registration update, because Django
sends queued operations on registration update. The test then waits for the
device log ``write 3/0/14=<value>`` and for the operation status
``CONFIRMED``.

The Firmware Over-the-Air (FOTA) scenarios upload a firmware binary for the
endpoint, which queues a write of Firmware Update ``5/0/1`` (Package Uniform
Resource Identifier (URI)) and dispatches it immediately. The client supports
two FOTA modes via ``flownexus fota mode auto|manual``:

- **Manual mode:** the client logs the URI without downloading it. The test
  drives Object 5 transitions with ``flownexus fota state <n>``,
  ``flownexus fota result <n>``, and ``flownexus fota report <state> <result>``
  (for co-reported ``5/0/3`` and ``5/0/5``). On ``DOWNLOADED`` (``2``), Django
  executes ``5/0/2`` and the client reports ``UPDATING`` (``3``). Writing the
  target version to ``3/0/3`` and re-registering triggers Django's ``/3`` read,
  which marks the update ``SUCCEEDED``::

      flownexus fota mode manual
      flownexus fota report 1 0
      flownexus fota state 2
      lwm2m write /3/0/3 -s 2.0.0-<run-id>
      lwm2m stop

- **Auto mode:** the client performs an HTTP ``GET`` from Django's
  ``/binaries/`` endpoint when ``5/0/1`` is written (routed through an
  in-process ``FirmwareFaultProxy`` that can inject HTTP 500 or mid-stream TCP
  drops), validates the payload, and applies the image or reports ``5/0/5``
  errors.

Tier-2 Renode + MCUboot FOTA tests live in ``test_fota_renode.py`` and run real
MCUboot RSA-2048 swap, signature rejection, and unconfirmed-image rollback on
an emulated ``nucleo_h753zi`` inside ``antmicro/renode:latest`` via
``make build-renode`` and ``make test-fota-renode``.

Fixture evaluation
------------------

Zephyr's ``pytest-twister-harness`` provides ``dut`` and ``shell`` fixtures
for a native simulator. With a prebuilt application, the documented direct
invocation is ``pytest --twister-harness --device-type=native --build-dir=...``
after adding its source directory to ``PYTHONPATH``. The fixtures launch the
binary and offer prompt-based stdin/stdout access. They do not allocate
service ports or test storage, and they do not supervise Django, Redis,
Leshan, or Celery. This harness keeps its own process transport because it
must create and correlate the complete local service run. The upstream shell
implementation remains the reference for prompt and command-echo behavior.
