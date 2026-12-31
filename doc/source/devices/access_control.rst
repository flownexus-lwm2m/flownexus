.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _access-control:

Access Control
==============

.. meta::
   :description: Understand flownexus access control: Site membership roles,
      Viewer, Operator, Admin, and Global Admin permissions, and single-tenant
      boundaries.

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
   * - Perform Operations (Read/Write/Execute), observe, and start firmware updates
     - No
     - Yes
     - Yes
     - Yes
   * - Manage Firmware (upload/delete)
     - No
     - No
     - No
     - Yes
   * - Manage members, roles, and API tokens of the Site
     - No
     - No
     - Yes
     - Yes
   * - Settings (Sites & Users) and Django ``/admin/``
     - No
     - No
     - No
     - Yes
   * - Transfer devices between Sites
     - No
     - No
     - Admin of both Sites
     - Yes
   * - Create users
     - No
     - No
     - No
     - Yes
   * - Grant or revoke Global Admin rights
     - No
     - No
     - No
     - Yes

Only Global Admins manage memberships.

Global Admins grant and revoke Global Admin rights in the Sites & Users tab of
the fleet settings, also when they create a user. Global Admin rights include
access to Django ``/admin/``. A Global Admin cannot change their own rights, so
at least one Global Admin stays.

Each membership also has a ``fleet_access`` flag. Users with the flag use the
fleet UI at ``/fleet/`` for that Site, and the fleet UI lists only these Sites.
Users without the flag on any Site (customer users) see only customer apps at
``/apps/<slug>/``.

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
- **Default Site:** New devices join the default Site when they first
  register or send data. Migration ``sensordata.0009`` creates this Site
  named "Default" (or adopts an existing Site with this name) and moves all
  devices without a Site into it. The default Site cannot be deactivated or deleted. Like any other
  Site, it has members: give a Site Admin the Admin role in the default Site
  to let them move new devices into their own Site.
- **Device transfer:** Global Admins and users with the Admin role in both
  Sites transfer devices, from the Sites & Users tab or from the Endpoints page
  of the source Site. Members of the source Site lose access to the devices
  and their stored data, and members of the target Site get it.
- **Shared firmware catalog:** Uploaded :term:`Firmware` binaries can be shared
  across Sites within the same deployment; :term:`FirmwareUpdate` history is
  filtered by Site.
- **Permissions tab:** Global Admins manage user roles, fleet access per Site,
  and device routing (including bulk transfer of devices from the default
  Site) from the Permissions tab. All users, also without fleet access, change
  their own password, language, and time zone on the profile page
  (``/account/``).

To exercise Role-Based Access Control (RBAC) locally across multiple Sites and
roles, run ``make run-mock-multi-site`` (see :ref:`quickstart-mock`).
