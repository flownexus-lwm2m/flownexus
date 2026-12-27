flownexus LwM2M client
######################

Lightweight M2M (LwM2M) client for ``native_sim`` and ``nucleo_h753zi``
(MCUboot), used by the flownexus device and End-to-End (E2E) tests. It follows
Zephyr's ``samples/net/lwm2m_client`` layout: ``main.c`` starts the network and
registration (RD) client, each LwM2M object has its own file, and LwM2M
interaction runs through the Zephyr ``lwm2m`` shell.

See ``doc/source/devices/zephyr_client.rst`` for Kconfig requirements and
``doc/source/getting_started/quickstart.rst`` for running against Compose.

Structure
*********

``src/main.c``
   Network and Security object setup, RD client, and L4 event callbacks. The
   engine pauses on network loss and resumes on recovery.
``src/device.c``
   Device object (``3``). Callbacks for reboot (``3/0/4``), factory reset
   (``3/0/5``), and writes to Coordinated Universal Time (UTC) offset
   (``3/0/14``) emit log lines for tests.
``src/sensors.c``
   Internet Protocol for Smart Objects (IPSO) temperature (``3303``) and
   humidity (``3304``) objects.
``src/fota.c``
   Firmware Update object (``5``). Supports ``manual`` mode (logs ``5/0/1`` and
   ``5/0/2`` for shell-driven transitions) and ``auto`` mode (downloads over
   Hypertext Transfer Protocol (HTTP) and stages images in memory on
   ``native_sim`` or via MCUboot flash image on ``nucleo_h753zi``).
``src/shell.c``
   ``flownexus`` shell commands to start the RD client, simulate network loss,
   switch Firmware Over-the-Air (FOTA) mode, and report Object 5 state/result.

To add an object, implement ``<name>_obj_init()`` in a new file, declare it in
``src/app.h``, and call it from ``main()``.

Build and run
*************

From the repository root::

   make run-native_sim [ENDPOINT=name]

This builds with ``CONFIG_LWM2M_APP_AUTOSTART=y`` and runs the client, which
registers at boot. The test builds start without autostart::

   make build-native_sim
   devtools/zephyr/client/build/zephyr/zephyr.exe --uart_stdinout

With ``--uart_stdinout``, shell and logs share one terminal. Without it, logs
stay on stdout and the shell runs on its own pseudo terminal (PTY), printed at
boot (attach with ``screen /dev/pts/N`` or start with ``--attach_uart``).

On ``native_sim``, the client uses native simulator offloaded sockets (NSOS)
(see ``boards/native_sim_native_64.conf``), so no virtual network tap interface
is needed. The default server is ``coap://127.0.0.1:5683``.

Overlays:

- ``overlay-dtls.conf``: Datagram Transport Layer Security (DTLS) 1.2 with X.509
  certificates, Connection ID (CID), and HTTPS FOTA with a client certificate.
  It compiles in the test-only credential sets of ``devtools/test-pki``;
  select one with ``zephyr.exe --pki-set=<set>`` (default ``e2e-dtls-1``) and
  start with ``flownexus start e2e-dtls-1 coaps://localhost:5684``. Use a host
  name, not an IP literal, so the client verifies the server certificate.
- ``overlay-bootstrap.conf``: bootstrap server
- ``overlay-queue.conf``: Queue Mode

Set ``CONFIG_FLOWNEXUS_FOTA_SEND_REPORT=n`` to report ``5/0/3`` and ``5/0/5``
only through Observe, without LwM2M Send.

Set ``CONFIG_LWM2M_APP_AUTOSTART=y`` to register with ``CONFIG_LWM2M_APP_ID``
at boot.

Shell
*****

::

   flownexus start <endpoint> [server-uri]      # first start
   lwm2m write /3303/0/5700 -f 21.5             # set a sensor value
   lwm2m send /3303/0/5700                      # LwM2M Send
   lwm2m update                                 # registration update
   lwm2m stop / lwm2m start <endpoint>          # deregister / restart
   flownexus net down / flownexus net up        # simulate network loss
   flownexus fota mode auto|manual              # select FOTA download mode
   flownexus fota state 2                       # set and send 5/0/3
   flownexus fota result 8                      # set and send 5/0/3, 5/0/5
   flownexus fota report 1 0                    # co-report 5/0/3 and 5/0/5
   lwm2m write /3/0/3 -s 2.0.0                  # firmware version
   lwm2m read /3/0/14 -s

The first start must use ``flownexus start`` (or autostart) to initialize the
client context. The optional server Uniform Resource Identifier (URI) overrides
``CONFIG_LWM2M_APP_SERVER``.

Tests
*****

Run Twister shell tests and overlay builds::

   make test-sim

Full-stack scenarios against Django and Leshan live in ``devtools/zephyr/e2e``.
