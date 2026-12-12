.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _access-control:

Access Control
==============

flownexus runs as a single-tenant application on a dedicated server per
deployment. Within one deployment, optional :term:`Site` groupings organize
devices and control which users can view telemetry or trigger operations. Sites
are internal organizational units (such as buildings or departments), not
customer isolation boundaries.

Roles and Permissions
---------------------

Each Site membership has a role. A higher role includes the rights of the lower
roles. Global Admins (Django superusers) have full system access across all
Sites.

.. list-table:: Capabilities by Role
   :header-rows: 1
   :widths: 34 16 16 16 18

   * - Capability
     - Viewer
     - Operator
     - Admin
     - Global Admin
   * - Devices, Data, and Firmware tabs (read-only)
     - Yes
     - Yes
     - Yes
     - Yes
   * - Perform Operations (Write/Execute) and start firmware updates
     - No
     - Yes
     - Yes
     - Yes
   * - Manage Firmware (upload/delete)
     - No
     - No
     - Yes
     - Yes
   * - Permissions tab and Django ``/admin/``
     - No
     - No
     - No
     - Yes
   * - Assign or transfer devices between Sites
     - No
     - No
     - No
     - Yes
   * - Create users and assign roles
     - No
     - No
     - No
     - Yes

Only Global Admins manage memberships.

Each membership also has a ``fleet_access`` flag. Users with the flag use the
fleet UI at ``/fleet/`` and the current device management pages for that
Site, and the fleet UI lists only these Sites. Users without the flag on any
Site (customer users) see only customer apps at ``/apps/<slug>/``.

Migration ``sensordata.0005`` replaced the six permission flags of earlier
releases. It maps each membership as follows and sets ``fleet_access`` on all
existing memberships:

- ``ADMIN`` becomes Admin.
- ``USER`` with ``can_perform_operations`` becomes Operator.
- Other ``USER`` memberships become Viewer, so firmware upload without
  operations is lost.

The migration prints each membership whose rights differ from its old flags
(for example an Admin with restricted flags, or a user without read flags), so
that a Global Admin can review it. All roles read firmware, so the migration
does not report memberships that gain only firmware read access.

Site Behavior and Device Routing
--------------------------------

- **Single Site per device:** Each :term:`Endpoint` belongs to at most one
  Site. Users can belong to multiple Sites and switch active Site context from
  the navigation bar (or select "All Sites" to view aggregated data across
  their assigned Sites).
- **Unassigned devices:** Devices without a Site remain operational and
  continue to ingest telemetry, create events, and execute Lightweight M2M
  (LwM2M) commands. Their data is visible only to Global Admins until assigned
  to a Site.
- **Shared firmware catalog:** Uploaded :term:`Firmware` binaries can be shared
  across Sites within the same deployment; :term:`FirmwareUpdate` history is
  filtered by Site.
- **Permissions tab:** Global Admins manage user roles, fleet access per Site,
  and device routing (including bulk assignment of unassigned devices) from the
  Permissions tab. All users can change their own password on the profile page.

To exercise Role-Based Access Control (RBAC) locally across multiple Sites and
roles, run ``make run-mock-multi-site`` (see :ref:`quickstart-mock`).
