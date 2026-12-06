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

Each user is assigned a role and per-site permissions for their Sites. Global
Admins have full system access across all Sites.

.. list-table:: Default Capabilities by Role
   :header-rows: 1
   :widths: 34 22 22 22

   * - Capability
     - Site User
     - Site Admin
     - Global Admin
   * - Devices tab (read-only)
     - Yes
     - Yes
     - Yes
   * - Data tab
     - Yes
     - Yes
     - Yes
   * - Firmware tab
     - No
     - Yes
     - Yes
   * - Manage Firmware (upload/delete)
     - No
     - Yes
     - Yes
   * - Perform Operations (Write/Execute)
     - No
     - Yes
     - Yes
   * - Permissions tab and Django ``/admin/``
     - No
     - No
     - Yes
   * - Assign or transfer devices between Sites
     - No
     - No
     - Yes
   * - Create users and assign permissions
     - No
     - No
     - Yes

- **Global Admin:** Full access across all Sites, including user creation,
  permission assignment, device-to-Site routing, and Django admin
  (``/admin/``).
- **Site Admin:** Firmware management and device operations within assigned
  Sites. Cannot view or manage user accounts, access the Permissions tab, or
  reassign devices between Sites.
- **Site User:** Read-only access to dashboards and telemetry within assigned
  Sites.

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
- **Permissions tab:** Global Admins manage user roles, per-Site permissions,
  and device routing (including bulk assignment of unassigned devices) from the
  Permissions tab. All users can change their own password on the profile page.

To exercise Role-Based Access Control (RBAC) locally across multiple Sites and
roles, run ``make run-mock-multi-site`` (see :ref:`quickstart-mock`).
