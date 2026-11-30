Django
======

The Django server hosts the REST API, manages the database, and provides a web interface
for data visualization and user management. This server acts as the backend
infrastructure that supports the entire IoT ecosystem by:

* **REST API**: Facilitates communication between the IoT devices and the server.
  The API endpoints handle requests for data uploads from devices, send control commands,
  and provide access to stored telemetry data.

* **Database Management**: Stores all the telemetry data, device information, user
  accounts, and configuration settings. The database ensures that data is organized,
  searchable, and retrievable in an efficient manner.

* **Web Interface**: Offers a user-friendly interface for data visualization and
  management. Through this interface, users can monitor device status, visualize
  telemetry data in real-time, manage user accounts, and configure device settings.


Build and Run
-------------

The Django server can also run locally without containers:

.. code-block:: console

  host:~/flownexus$ uv sync --no-dev
  host:~/flownexus$ uv run --no-dev server/django/django_start.sh

The server will be available at ``http://localhost:8000/admin``.


Testing
.......

For testing documentation, see :doc:`/devtools`.

Database Model
--------------

The database model is the core of the Django server. It aims to store
information according to the Lightweight M2M (LwM2M) resource model. The
advantage is that data can be stored in a generic way and the server can be
extended with new resources without changing the database schema.

The server application logic only has to handle higher level events. Those
events are situations where multiple resources are associated (e.g.
Temperature, Pressure, Humidity, Acceleration). Those multiple resources are
linked in the event, together with a timestamp. The event itself is represented
by the database model in a generic way, several custom event types can be
created by the application logic.

The class diagram below shows the database schema of the ``sensordata`` Django
app.

.. mgram:: ../diagrams/database_model.mgram
   :caption: Database model of the sensordata Django app

.. glossary::

  Endpoint
    IoT devices using the LwM2M protocol in the network, identifiable by a
    unique name, e.g. ``urn:imei:123456789012345``.

  ResourceType
    Defines resource data points comprehensively, annotating each with a unique
    object-resource ID combination, a descriptive name, and specifying the
    expected data type.

  Resource
    A specific piece of data or functionality within an LwM2M Object. Resources
    represent attributes or actions and are identified by Resource IDs within
    an Object.

    In the database Model a Resource represents an individual data value from one
    IoT device, annotated with timestamps, applicable data types, and linked
    to both the device and resource type for which the data is relevant.

  Event
    A collection for significant occurrences reported by endpoints. Events and
    Resources are linked to each other via EventResource table.

  EventResource
    Acts as a junction table forming a many-to-many relationship between events
    and their constituent resources, enabling flexible association without
    direct modification to the core events or resources tables.

  EndpointOperation
    Represents actionable commands or processes targeted at endpoints, tracking
    the operation type, status, and scheduling through timestamps, also
    detailing the transmission attempts and last action.

  Firmware
    Stores metadata about firmware binaries that are available for devices to
    download and install. Each record includes a version identifier, the name
    of the file, a URL from where the device can retrieve the firmware, and
    timestamps for tracking when each firmware record was created and last
    updated.

  FirmwareUpdate
    Tracks the lifecycle of a firmware update for an endpoint. A database
    partial unique constraint allows at most one active update per endpoint.
    Each record stores:

    - Server-owned ``status`` (see :doc:`ota` for the lifecycle states),
      ``failure_reason``, and ``completed_at``.
    - Raw device-reported ``state`` (``5/0/3``) and ``result`` (``5/0/5``).
    - References to the ``5/0/1`` write and ``5/0/2`` execute operations.

   Site
     Represents an organizational unit for grouping devices within a single deployment.
     Devices (Endpoints) belong to exactly one Site, and users can be assigned
     to one or multiple Sites with specific roles and permissions.

   SiteMembership
     Links users to Sites with role-based access control. Defines permissions
     for viewing data, managing firmware, performing device operations, and
     administrative functions within a Site context.


Access Control
--------------

The system supports multi-site deployments with role-based access control.
See :doc:`/access_control` for detailed documentation on:

* Site organization for grouping devices
* Role hierarchy (Site User, Site Admin, Global Admin)
* Permission system and feature access
* User management workflows
* Mock environment scenarios for testing
