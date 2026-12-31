.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _ref-leshan-contract:

Leshan Contract
===============

.. meta::
   :description: Leshan and Django internal HTTP contract: ingest requests from
      Leshan, command requests to Leshan, and golden contract files under
      contract/leshan/.

Leshan and Django communicate over two internal HTTP APIs. The golden files in
``contract/leshan/`` record the exact requests and responses and are the
reference for both sides. See ``contract/leshan/README.rst`` for the file
format and re-recording command.

.. list-table:: Leshan and Django Interfaces
   :header-rows: 1
   :widths: 18 40 42

   * - API
     - Direction and Base URI
     - Configuration
   * - Ingest API
     - Leshan to Django, ``/flownexus/ingest/``
     - ``DATA_SENDER_URI`` on Leshan (default ``http://0.0.0.0:8000``)
   * - Command API
     - Django to Leshan, ``/api/clients/``
     - ``LESHAN_URI`` on Django (default ``http://0.0.0.0:8080``); Leshan
       listens on port ``8080``

Leshan sends ``FLOWNEXUS_LESHAN_TOKEN`` in the ``X-Flownexus-Token`` header on
every ingest request. Django rejects ingest requests without a matching token
with HTTP ``403`` (failing closed when ``FLOWNEXUS_LESHAN_TOKEN`` is empty),
and Leshan exits at startup if ``FLOWNEXUS_LESHAN_TOKEN`` is unset or blank.
The command API has no authentication and runs only on the private container
network (see :ref:`sec-boundaries`).

.. _ref-ingest-api:

Ingest API
----------

Leshan sends registration events and device values, both as ``POST`` requests
with a JSON body. Device values reach Django through a Lightweight M2M (LwM2M)
Send, a notification of an observed path, or the answer to a read or Observe
request of the command API. Leshan observes only the paths that Django requests.

Registration Events
...................

Leshan posts each registration change to ``/flownexus/ingest/registration``
with the body ``{"ep": <endpoint>, "event": <event>, "time": <ISO 8601>}``.
``registered`` and ``updated`` also carry ``"lifetime"`` (seconds) and
``"binding_mode"`` (LwM2M binding letters, for example ``"U"``). Leshan adds
``Q`` when the client uses queue mode, also for an LwM2M 1.1 client that
signals it with the ``Q`` parameter. Both fields are optional; Django stores
them on the endpoint and derives the reachability of the
:ref:`ref-public-api` from them. Every event carries
``"transport_security"``: ``"dtls_x509"`` for a registration over DTLS with
an X.509 client certificate on port ``5684``, ``"plaintext"`` for plaintext
CoAP on port ``5683`` (see :ref:`sec-device`). If Django answers a
plaintext ``registered`` event, ``updated`` event, Send, or notification with
HTTP ``403`` and ``"code": "transport_downgrade"``, Leshan removes the
registration from its store without an ``unregistered`` event and logs
``security.registration_evicted``. Django stores ``transport_security`` on the
endpoint and answers a plaintext registration event or Send of an
endpoint recorded as ``dtls_x509`` with this ``403``, logs the audit event
``security.transport_downgrade_blocked``, and stores nothing. A plaintext
endpoint is upgraded to ``dtls_x509`` on its first DTLS registration or Send,
never back. Django rejects registration events and Send requests
without ``transport_security`` with ``400``. A ``403`` without this code, such as a
token mismatch, leaves the registration in place. The device's next Update
fails with ``4.04``, and it registers again. Single and composite read
responses carry no ``transport_security``. If Django is unreachable while a
plaintext registration of a DTLS endpoint arrives, Leshan drops the event after
its retries and keeps the plaintext registration until Django refuses a later
event or Send, or until it expires. Commands of Django do not use such a
registration (``transport`` parameter in :ref:`ref-command-api`). Disable
plaintext CoAP to rule it out.
Golden file:
``contract/leshan/ingest/registration_lifecycle.json``.

.. list-table:: Registration Event Handling
   :header-rows: 1
   :widths: 16 32 52

   * - ``event``
     - Cause and ``time``
     - Django Action
   * - ``registered``
     - LwM2M Register; registration time
     - Marks the endpoint registered, reads ``/3`` via ``read_device_object``
       if a read is due (see :ref:`ref-device-object-read`), reads ``/5`` via
       ``read_firmware_object`` for active non-``PENDING`` FOTA updates, sets
       all observations to ``PENDING``, and dispatches pending operations and
       observations.
   * - ``updated``
     - LwM2M Update; time of the update
     - Reads ``/3`` if a read is due (see :ref:`ref-device-object-read`), reads
       ``/5`` for active non-``PENDING`` FOTA updates, and dispatches pending
       operations and observations.
   * - ``unregistered``
     - LwM2M De-register or expired registration; Leshan time of the event.
       Includes ``"expired": true`` on lifetime expiry and ``"expired": false``
       on explicit de-registration. Not sent when a new registration replaces
       the old one (device reboot).
     - Marks the endpoint not registered and sets its observations to
       ``PENDING``.

Django creates an unknown :term:`Endpoint` on the first event. It stores each
event as a resource of the internal object ``10240`` (see
:ref:`ref-lwm2m-types`) with the event time in epoch milliseconds as value and
as ``timestamp_created`` (see :ref:`dev-database` for the LwM2M-first modeling
rationale). Object ``10240`` exists only in Django and is not part of the wire
format. Primary-key deduplication ignores duplicate retries from Leshan without
re-triggering side effects. An event older than the endpoint's newest stored
registration event, such as a late retry, is stored without changing the
registration state.

.. _ref-device-object-read:

Device Object Read
..................

The Celery task ``read_device_object`` reads ``/3`` through the command API and
stores the content with the composite resource serializer. Django, not Leshan,
decides which objects to read after a registration. Django enqueues the task in
these cases:

- **Version check:** On each ``registered`` or ``updated`` event while a FOTA
  update is ``UPDATING``, ``VERIFYING``, or ``DOWNLOADED`` with an
  ``AMBIGUOUS`` execute, and on a ``registered`` event while it is
  ``DOWNLOADED`` with a ``SENDING`` execute. Also when the device reports the
  update result ``1`` (success) in Object 5 before Django has verified the new
  version. No other rule of this section suppresses these reads.
- **Missing or old metadata:** On a ``registered`` event if no read of ``/3``
  succeeded in the last 24 h, and on an ``updated`` event if none succeeded in the
  last 24–30 h. The exact limit is fixed for each endpoint and spreads the reads
  of a fleet. After a failed read, an ``updated`` event does not cause a new one
  for 1 h. A ``registered`` event ignores this wait.
- **Deferred read:** At the next contact of the device (``registered`` or
  ``updated`` event, or Send or notification of a Queue Mode device), without the
  1 h wait.

Except for a version check, Django does not enqueue a second task for an endpoint
while one waits for a worker. This limit ends when the task starts, or 5 min
after the task was enqueued, so a lost task blocks later reads only for this
time. While a deferred read waits for its answer (15 s at most), only a
``registered`` event or a version check enqueues another one.

Django defers the read if a Queue Mode device already sleeps when the task starts
(no request to Leshan) or if Leshan answers ``503`` or ``504`` for a Queue Mode
device. It logs ``device.read_object3_deferred`` at ``INFO``. The read stays
deferred until a read succeeds or the device answers with an error or invalid
content. Django logs a failed read at ``ERROR`` as ``device.read_object3_failed``,
or as ``device.read_object3_invalid`` for invalid content.

Registration Batches
....................

Leshan collects registration events of all devices and posts them to
``/flownexus/ingest/registration/batch`` with the body
``{"items": [<body>, ...]}``. Each item is the body of a request to
``/flownexus/ingest/registration``. Django accepts 1 to 500 items and answers
any other number with ``400``. ``INGEST_BATCH_MAX_SIZE`` and
``INGEST_BATCH_FLUSH_MS`` apply as for :ref:`ref-telemetry-batches`. A single
collected event goes to ``/flownexus/ingest/registration``.

Leshan holds back an event of a device that still has a request in flight. The
event joins a later batch, so the order per device is kept and one slow request
does not stall other devices.

Django applies the items in array order, and a device can appear more than once.
The answer and its handling in Leshan are the same as for a telemetry batch,
including the item status ``500`` and the ``transport_downgrade`` rule. If Django
answers the whole batch with a 4xx status, Leshan posts its items as single
requests. This also covers a Django version without this endpoint.

If an item gets the status ``500``, Django does not apply the later items of the
same endpoint and reports ``500`` for them too. Leshan can deliver these single
requests in another order. Django then stores a late ``registered`` event as older
than the last event and does not set the observations to ``PENDING``, but the
``updated`` event still reads ``/3`` if due and restores missing observations.

Django enqueues each Celery task at most once per endpoint and batch, and only if
the endpoint is registered after the last item. It publishes one endpoint event
per site.

LwM2M Send
..........

Leshan posts each LwM2M Send to ``/flownexus/ingest/resource/timestamped``
with the body ``{"ep": <endpoint>, "transport_security": <transport>, "val":
[{<timestamp>: {"nodes": {<path>: <node>}}}]}``, with ``transport_security``
as in registration events. For Queue Mode endpoints, Leshan marks the registration awake
(``PresenceServiceImpl.setAwake``) before forwarding the Send so Django's
post-ingest Queue Mode hook can dispatch queued operations while the device is
still reachable. Each Send also refreshes the registration in Leshan (address
and lifetime, for DTLS Connection ID sessions behind NAT) without an
``updated`` event to Django. ``val`` has one entry per timestamp. The key is an
ISO 8601 timestamp: the device timestamp when present, or the time Leshan
received the message. Django still accepts ``"null"`` (using its own reception
time) for backwards compatibility. Each node uses the Leshan JSON form of an
LwM2M node (``kind``, ``id``, ``type``, ``value``, ``values``, ``instances``,
``resources``).

Django stores the resource node kinds as follows:

- ``singleResource``: one value with resource instance ID ``-1``.
- ``multiResource``: one value per key of ``values``, with the key as
  resource instance ID (``0``–``65534``). The report is complete, so
  Django removes the current values of instances that it does not list,
  unless a newer value is stored.
- ``resourceInstance``: one value. The path must have four segments
  (``/object/instance/resource/instance``).

Leshan sends ``OBJLNK`` values as ``"<object id>:<instance id>"`` strings.

.. list-table:: Ingest Golden Files
   :header-rows: 1
   :widths: 45 55

   * - Golden File in ``contract/leshan/ingest/``
     - Device Input
   * - ``send_single_resource.json``
     - Send of one resource
   * - ``send_multiple_resources.json``
     - Send of resources from two objects
   * - ``send_object_instance.json``
     - Send of a whole object instance
   * - ``send_cached_timeseries.json``
     - Send of cached values, each with its own timestamp
   * - ``send_fota_state.json``
     - Send of Firmware Update state (``5/0/3``)
   * - ``send_fota_state_and_result.json``
     - Co-reported Firmware Update state (``5/0/3``) and result (``5/0/5``)
   * - ``notify_resource.json``
     - Notification of an observed resource
   * - ``notify_object_instance.json``
     - Notification of an observed object instance (``5/0``)
   * - ``dtls_registration_and_send.json``
     - Registration, Send, and De-register over DTLS

Notifications
.............

Leshan posts each notification of an observed path to
``/flownexus/ingest/resource/timestamped`` with the body of a Send plus
``"source": "observe"``. Django treats a missing ``source`` as ``"device"``
(Send). For an observed object instance, Leshan splits the instance, so the keys
of ``nodes`` are always resource paths. As for a Send, Leshan marks a Queue Mode
registration awake, refreshes the registration, and applies the
``transport_downgrade`` rule.

Leshan does not forward an error notification. It drops the observation, and
Django observes the path again at the next contact with the endpoint. Golden
files: ``notify_resource.json`` and ``notify_object_instance.json``.

.. _ref-telemetry-batches:

Telemetry Batches
.................

Leshan collects Sends and notifications of all devices and posts them to
``/flownexus/ingest/resource/timestamped/batch`` with the body
``{"items": [<body>, ...]}``. Each item is the body of a request to
``/flownexus/ingest/resource/timestamped``. Django accepts 1 to 500 items and
answers any other number with ``400``.

Leshan posts the collected items when one of these conditions is met:

- The batch contains ``INGEST_BATCH_MAX_SIZE`` (default ``50``) items.
- ``INGEST_BATCH_FLUSH_MS`` (default ``100``) milliseconds have passed since the
  first item. If ``INGEST_MAX_CONCURRENCY`` requests are in flight at that time,
  the batch continues to grow until it is full or a request ends.
- Leshan posts a Firmware Update report of a device that has an item in the
  batch.
- Leshan shuts down.

A single collected item goes to ``/flownexus/ingest/resource/timestamped``.
Sends and notifications that contain a resource of the Firmware Update object
(``5``) are never batched, because Django compares them with values of earlier
requests. Registration events have their own batches (see
`Registration Batches`_).

Django stores all valid items in one transaction and answers ``200`` with
``{"accepted": <count>, "rejected": [{"index", "status", "detail", "code"}]}``.
``index`` is the position in ``items``, and ``code`` is present only for
``transport_downgrade``. A rejected item does not affect the other items.
Leshan handles ``status`` as follows:

- **400 or 403:** Handles the item like a rejected single request, including the
  ``transport_downgrade`` rule.
- **500:** Retries this item alone as a single request. Django reports this
  status for an item that causes an unexpected error.

If Django answers the whole batch with a 4xx status, Leshan posts its items as
single requests. After a 5xx status or a connection error, Leshan retries the
whole batch.

Events and Duplicates
.....................

Django creates an :term:`Event` when a Send contains more than one path or more
than one timestamp and links each stored :term:`Resource` directly through
``event_id``. Django skips any resource that has no :term:`ResourceType` row.
For device-timestamped Sends, ingest is idempotent on the natural primary key
``(endpoint, resource_type, instance_id, resource_instance_id,
timestamp_created)``: duplicate deliveries keep the first stored value and drop
the copy. Values without a device timestamp receive server reception time and
cannot be deduplicated.

Leshan rejects a Send that contains two values of one path with the same
timestamp and returns Constrained Application Protocol (CoAP) ``4.00`` to the
device. Because the Zephyr data cache stores timestamps in seconds, writing a
cached resource more often than once per second causes the device to lose the
entire Send.

Single and Composite Resources
..............................

Django also accepts ``/flownexus/ingest/resource/single``
(``{"ep", "obj_id", "val": <node>}``) and
``/flownexus/ingest/resource/composite`` (``{"ep", "val": {"/<obj>":
<object node>}}``). Leshan does not send these requests. The mock device
simulator in ``devtools/mock`` uses the single resource format, and
``read_device_object`` uses the composite resource serializer directly. No
golden files exist for these formats.

Responses and Delivery
......................

Django answers ``201`` for a stored request (``200`` for a batch), ``400`` for an
invalid body, and ``403`` for a missing or invalid ``X-Flownexus-Token``. Leshan
handles the response to a single request as follows:

- **2xx:** Marks the request complete.
- **4xx:** Logs the error and drops the request.
- **5xx or connection error:** Retries with exponential backoff (2 s, then
  doubled) for 6 attempts in total. The last attempt starts about 62 s after
  the first one, after which Leshan drops the request.

Each attempt has an HTTP timeout of 10 s. Leshan keeps at most
``INGEST_MAX_CONCURRENCY`` (default ``32``) HTTP requests in flight across all
devices; excess requests wait in a bounded in-memory queue (up to 10000 items,
prioritizing registration events over telemetry) and are dropped if the queue
is full. Pending retries are also kept in memory only, up to 10000 items at a
time. Each item of a batch counts towards both limits. On shutdown, Leshan
posts the collected and queued requests for up to 4 s and drops pending
retries.

Leshan sends the requests of one device one at a time, in the order in which it
handled the messages. Later requests do not wait for a retry, so a retried
request can arrive after them.

Each ingest request runs inside a single database transaction and schedules
Celery tasks with ``transaction.on_commit``, so an HTTP ``500`` rolls back
without partial writes before Leshan retries. The exception is a telemetry batch
that fails with an unexpected error: Django then stores each item in its own
transaction. A registration batch stays in one transaction, with a savepoint for
each item after such an error.

If the Celery broker refuses a task after the commit, Django logs
``ingest.enqueue_failed`` and still answers with success, because a retry of the
stored request would not enqueue the task. After failed attempts of 2 s in total,
it skips the remaining tasks of the request. A later event of the device enqueues
the work again.

Each Django process caches ``ResourceType`` rows for 60 s, so a changed data
type affects ingest after this time at the latest. A new row takes effect
immediately.

.. _ref-command-api:

Command API
-----------

Django sends commands to ``/api/clients/{endpoint}/{path}`` on Leshan.
``{path}`` is an LwM2M path such as ``3``, ``3/0``, or ``5/0/1``.

.. list-table:: Command API Methods
   :header-rows: 1
   :widths: 12 24 64

   * - Method
     - LwM2M Operation
     - Path and Body
   * - ``GET``
     - Read
     - Any path. No body.
   * - ``PUT``
     - Write (replace)
     - Resource path. The body is one LwM2M node of kind ``singleResource``,
       for example ``{"id": 14, "kind": "singleResource", "value": "+02:00",
       "type": "STRING"}``. ``type`` is ``STRING``, ``INTEGER``,
       ``UNSIGNED_INTEGER``, ``FLOAT``, ``BOOLEAN`` (``true``, ``false``, ``0``,
       or ``1``), ``OPAQUE`` (hex string), or ``TIME`` (epoch milliseconds).
   * - ``POST``
     - Execute
     - Resource path. An optional plain-text body holds the execute arguments.
   * - ``POST`` ``{path}/observe``
     - Observe
     - Object instance or resource path. No body. The answer contains the
       current value in ``content``, as for a read.
   * - ``DELETE`` ``{path}/observe``
     - Cancel Observation
     - Observed path. No body. Leshan drops the observation even if the device
       does not answer.
   * - ``PUT`` ``{path}/attributes``
     - Write-Attributes
     - Object instance or resource path. The body holds ``pmin``, ``pmax``,
       ``gt``, ``lt``, and ``st``, all optional. ``null`` removes the attribute
       from the device.
   * - ``GET`` ``observations``
     - None
     - Lists the observed paths of the current registration:
       ``{"observations": ["/3303/0/5700"]}``. Sends nothing to the device.

The command API accepts three query parameters:

- ``timeout``: Seconds Leshan waits for the device response, as a positive
  integer. The default is 5 s.
- ``format``: Content format name for the downlink request, for example Concise
  Binary Object Representation (``CBOR``). Without it, Leshan selects the
  content format.
- ``transport``: Required transport of the registration, ``dtls_x509`` or
  ``plaintext``. Leshan answers ``404`` and sends nothing to the device if the
  registration uses another transport. Django sets ``dtls_x509`` for each
  endpoint recorded as ``dtls_x509``, so a command never reaches a plaintext
  registration of such an endpoint.

Leshan answers ``400`` for an invalid ``timeout``, an unknown ``format`` or
``transport``, or a written resource whose ``id`` differs from the resource ID in
the path.

The response body is JSON. When the device answers, the body contains ``status``
(Leshan response code name), ``code`` (CoAP code, for example ``2.05``),
``content`` (the read node, for a successful read or Observe only),
``received_at`` (ISO 8601 UTC timestamp when Leshan received ``content``), and
``error`` (the device error message, if sent).

.. list-table:: Command API HTTP Status Codes
   :header-rows: 1
   :widths: 10 52 38

   * - Status
     - Meaning
     - Body Fields
   * - ``200``
     - Device answered with success (CoAP ``2.xx``).
     - ``status``, ``code``, ``content``, ``received_at``
   * - ``400``
     - Invalid path, body, query parameter, or request.
     - ``error``
   * - ``404``
     - No registered client with this endpoint name, none over the required
       ``transport``, or no observation of the path to cancel.
     - ``error``
   * - ``502``
     - Device answered with an error (CoAP ``4.xx`` or ``5.xx``).
     - ``status``, ``code``, ``error``
   * - ``502``
     - Device response is invalid, or the device answered an Observe request
       without observing the path.
     - ``error`` (no ``code``)
   * - ``503``
     - Client sleeps, or Leshan rejected or cancelled the request.
     - ``error``
   * - ``504``
     - Device did not answer within ``timeout``.
     - ``error``

.. list-table:: Command Golden Files
   :header-rows: 1
   :widths: 45 55

   * - Golden File in ``contract/leshan/command/``
     - Case
   * - ``read_device_object.json``
     - Read of ``/3``, ``200``
   * - ``read_firmware_object.json``
     - Read of ``/5`` for Firmware Over-the-Air (FOTA) reconciliation, ``200``
   * - ``read_object_instance.json``, ``read_resource.json``
     - Read of ``3303/0`` and of ``3303/0/5700``, ``200``
   * - ``write_resource.json``
     - Accepted write, ``200``
   * - ``write_package_uri.json``
     - Write of Firmware Update Package URI (``5/0/1``), ``200``
   * - ``execute_resource.json``
     - Execute without arguments, ``200``
   * - ``execute_fota_update.json``
     - Execute of Firmware Update (``5/0/2``), ``200``
   * - ``write_rejected.json``
     - Write of a read-only resource, ``502`` with code ``4.05``
   * - ``device_timeout.json``
     - Write to an offline device, ``504``
   * - ``execute_timeout_504.json``
     - Execute of ``5/0/2`` to an offline device, ``504``
   * - ``unknown_endpoint.json``
     - Command for an unregistered endpoint, ``404``
   * - ``transport_mismatch.json``
     - Command that requires DTLS for a plaintext registration, ``404``
   * - ``observe_resource.json``, ``observe_object_instance.json``
     - Observe of a resource and of ``5/0``, ``200``
   * - ``observe_rejected.json``
     - Observe of an unknown object instance, ``502`` with code ``4.04``
   * - ``cancel_observation.json``
     - Observe, list, cancel, and list again, ``200``
   * - ``write_attributes.json``
     - Accepted Write-Attributes, ``200``
   * - ``invalid_request.json``
     - Unknown format and mismatched resource ID, ``400``

.. _ref-command-mapping:

Django Operation Mapping
........................

The Celery task ``send_operation`` atomically claims a ``QUEUED``
:term:`EndpointOperation` as ``SENDING`` and sends it to
``{object}/{instance_id}/{resource}`` (``instance_id`` defaults to ``0``).
Django sends an operation of type ``read`` as read without ``format``, to
``{object}/{instance_id}`` if it has no resource. It sends resources of data type
``NONE`` as execute without a body, and all other resources as write with
``format=CBOR``. The task writes the outcome only if the operation is still
``SENDING`` (preserving mid-flight cancellations):

.. list-table:: Command Response to EndpointOperation Status Mapping
   :header-rows: 1
   :widths: 28 18 54

   * - Leshan Response or Error
     - New Status
     - Behavior
   * - HTTP ``2xx``
     - ``CONFIRMED``
     - Increments ``transmit_counter`` and advances active FOTA state if linked
       to ``5/0/1`` or ``5/0/2``. For a read, Django stores ``content`` in the
       same transaction.
   * - HTTP ``2xx`` for a read, but ``content`` is missing or invalid
     - ``FAILED``
     - Fails at once without retry and stores no values; increments
       ``transmit_counter``.
   * - HTTP ``502`` with CoAP ``code``
     - ``FAILED``
     - Fails at once without retry; increments ``transmit_counter``.
   * - HTTP ``400``
     - ``FAILED``
     - Fails at once without retry (invalid request); increments
       ``transmit_counter``.
   * - HTTP ``404`` or ``503``
     - ``QUEUED``
     - Does not increment ``transmit_counter``; device is unregistered or
       sleeping and is dispatched on the next registration, registration
       update, or LwM2M Send (Queue Mode).
   * - HTTP ``504`` or client read timeout on execute (``NONE``) or FOTA
       ``5/0/1`` write
     - ``AMBIGUOUS``
     - No blind retry; increments ``transmit_counter``. For Object 5, Django
       reads ``GET /api/clients/{ep}/5`` (immediately and on reconnect) and
       re-queues only if device state proves the command did not take effect.
       The empty ``5/0/1`` write that aborts a cancelled update can be repeated
       and follows the next row instead (see :ref:`lwm2m-fota-failures`).
   * - Any other ``5xx`` or connection error
     - ``QUEUED`` or ``FAILED``
     - Increments ``transmit_counter``; re-queues while below 3 attempts, then
       marks ``FAILED`` at 3 attempts.

Operations stuck in ``SENDING`` longer than ``STALE_SENDING_SECONDS`` (35 s,
``DEVICE_TIMEOUT + 30``) after a worker crash are recovered on the next
``process_pending_operations`` run using the same rules: ``AMBIGUOUS`` for
execute or a non-empty ``5/0/1`` write, ``FAILED`` at 3 attempts, or ``QUEUED``
otherwise. A read is never ``AMBIGUOUS``.

A read stays ``QUEUED`` while an earlier write or execute of the endpoint is
``QUEUED`` or ``SENDING``. Django dispatches the waiting reads when that operation
gets its final status. The answer to a read does not advance or fail a FOTA
update, because it can be older than the update; only the reads that Django
starts itself (``/3`` and ``/5``) do.

.. _ref-observe-reconcile:

Observations
............

Leshan keeps observations in memory only and drops them when the registration
ends. Django stores the wanted observations of an endpoint as
:term:`Observation` rows. While a FOTA update is active, Django also wants
``/5/0``, without a row. The Celery task ``reconcile_observations`` reads the
``observations`` list of Leshan and removes the difference:

- For a ``PENDING`` row, or an ``ACTIVE`` row that Leshan does not list, it
  sends Write-Attributes and then Observe.
- It cancels each observation in the list that Django does not want.
- During a FOTA update, it dispatches the queued ``5/0/1`` write only after the
  Observe attempt on ``/5/0`` ended. A failed attempt does not stop the update,
  but after ``404`` or ``503`` the write waits for the next contact.

The task runs when an observation is created or cancelled, when a FOTA update
ends, and with each dispatch of pending operations. A Send or notification of a
Queue Mode device triggers the dispatch only if an operation or observation is
pending.

.. list-table:: Command Response to Observation Status Mapping
   :header-rows: 1
   :widths: 40 18 42

   * - Leshan Response or Error
     - New Status
     - Behavior
   * - HTTP ``200`` for Observe
     - ``ACTIVE``
     - Stores the value in the answer like a notification.
   * - HTTP ``400`` or ``502``
     - ``FAILED``
     - Stores the reason. Django tries again after the next registration. A
       rejected Write-Attributes counts only if the row has attributes.
   * - Any other status, timeout, or connection error
     - ``PENDING``
     - The task stops. Django tries again at the next contact.

.. _ref-leshan-timeouts:

Timeouts
--------

.. list-table:: Leshan and Django Timeouts
   :header-rows: 1
   :widths: 50 50

   * - Timeout
     - Value
   * - Device response (command API ``timeout``)
     - 5 s (default and value that Django sends)
   * - HTTP request from Django to command API
     - Device timeout + 5 s (10 s)
   * - Stale ``SENDING`` operation recovery
     - Device timeout + 30 s (35 s)
   * - HTTP request from Leshan to ingest API
     - 10 s per attempt
   * - Ingest retries
     - 2, 4, 8, 16, and 32 s between the 6 attempts
