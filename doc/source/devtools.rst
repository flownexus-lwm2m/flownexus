Devtools & Testing
==================

Testing
-------

Compliance Checks
...................

Run code formatting, linting, and git validation::

  host:~/flownexus$ make compliance

Run Zephyr checkpatch on the native_sim client (needs the Zephyr tree in
``../zephyr``)::

  host:~/flownexus$ make checkpatch

CI Targets
..........

``make checks`` runs what the CI workflow ``checks.yml`` runs: the unit
tests, compliance, the documentation build and the deployment lint.
``make system-test`` runs what ``system_test.yml`` runs: checkpatch, the
native_sim build and twister tests, the container images, the gateway
contract check, the image smoke test and the end-to-end (E2E) scenarios.
``make test-all`` runs both.

Unit Tests
..........

Run the Django tests::

  host:~/flownexus$ make test-django

Run the Leshan gateway unit tests. They run Maven in the Maven image of
``server/leshan/Containerfile``, so they need Podman or Docker but no local
Java::

  host:~/flownexus$ make test-leshan

Run all unit tests (Django, Leshan and the E2E harness tests)::

  host:~/flownexus$ make test-unit

System Tests
............

System tests need a container runtime (Podman or Docker), the Leshan image
from ``make leshan-image``, and the Zephyr toolchain. Set
``FLOWNEXUS_LESHAN_IMAGE`` to use a different image, for example one pulled
from GHCR.

Check the Leshan gateway against the golden files in ``contract/gateway``::

  host:~/flownexus$ make test-contract

Run the E2E scenarios (native_sim plus isolated Django, Redis, Celery, and
Leshan)::

  host:~/flownexus$ make test-e2e

Both targets build the native_sim binary first, unless
``FLOWNEXUS_ZEPHYR_BINARY`` names a binary.

Run the native_sim twister tests (shell test and overlay builds) without the
server stack::

  host:~/flownexus$ make test-sim

Run the Tier-2 Renode + MCUboot Firmware Over-the-Air (FOTA) E2E tests on an
emulated ``nucleo_h753zi`` (requires ``antmicro/renode:latest``,
``/dev/net/tun``, and the Zephyr Advanced RISC Machine (ARM) Software
Development Kit (SDK))::

  host:~/flownexus$ make build-renode
  host:~/flownexus$ make test-fota-renode

Development Tools
-----------------

Mock Simulation
...............

Python-based device simulator for development and testing.

Run integrated development environment::

  host:~/flownexus$ make run-mock

This starts Redis, Django, Celery, and Mock Simulation with a temporary database.

Standalone simulator::

  host:~/flownexus$ uv run --group mock python devtools/mock/run.py --config devtools/mock/config.yaml

**Scenarios:**

*   **default**: 5 devices, 1 site (``make run-mock``)
*   **multi-site**: 15 devices, RBAC testing (``make run-mock-multi-site``)

Scenario files are in ``devtools/mock/scenarios/``.

Zephyr Simulation
..................

The Lightweight M2M (LwM2M) client in ``devtools/zephyr/client`` runs as a
``native_sim`` binary with host sockets, so no TAP setup is required. It is
driven through the Zephyr ``lwm2m`` shell, see
``devtools/zephyr/client/README.rst``.

.. code-block:: console

  # Build the binary
  host:~/flownexus$ make build-sim

  # Run it against a local Leshan on coap://127.0.0.1:5683
  host:~/flownexus$ devtools/zephyr/client/build/zephyr/zephyr.exe --uart_stdinout
  uart:~$ flownexus start my-device

Documentation
.............

Build the HTML documentation with ``make doc-html`` (output in
``doc/build/html/index.html``) or serve it with live reload on
``http://localhost:8001``::

  host:~/flownexus$ make doc

External Resources
------------------

.. seealso::
   * `Zephyr LwM2M API <https://docs.zephyrproject.org/latest/connectivity/networking/api/lwm2m.html>`_
   * `Zephyr LwM2M Client Sample <https://docs.zephyrproject.org/latest/samples/net/lwm2m_client/README.html>`_
   * `Zephyr Native Sim Board <https://docs.zephyrproject.org/latest/boards/native/native_sim/doc/index.html>`_
