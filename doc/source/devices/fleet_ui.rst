.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _fleet-ui:

Fleet UI
========

.. meta::
   :description: Use the flownexus fleet UI to inspect endpoints, view
      telemetry, perform LwM2M operations, manage firmware updates, and
      administer sites.

The fleet UI at ``/fleet/`` shows the endpoints of your sites and queues
operations and firmware updates for them. What you can change depends on your
role in the site: Viewer views the data and exports CSV, Operator also reads
from the device, writes, executes, reboots, observes, and starts and cancels
firmware updates, Admin also manages members and API tokens (see :doc:`access_control`).

Sites and Navigation
--------------------

- **Site switcher (top bar):** Selects the site that all pages show. Users with
  more than one site also get **All sites**, which is read-only: switch to a
  single site to read, write, execute, reboot, observe, or start updates.
- **Soon:** Pages and tabs with this label (Issues, Logs & Metrics, Rollouts,
  and the endpoint tabs Config, Logs & Metrics, Coredumps) are not available
  yet.
- **User menu:** Profile (password, language, time zone, memberships), theme
  (light, dark, system), language, and log out. The tooltip of a time shows
  UTC.

Language and Time Zone
----------------------

Every signed-in user, also without fleet UI access, sets the language and time
zone in the **Language and time zone** card of the profile page
(``/account/``). The **Profile** and **Language** entries of the user menu
open it. A new value applies from the next page load. **Browser default**
follows the browser:

- **Language:** English or German. Without a profile language, the UI uses the
  ``Accept-Language`` header of the browser, and English if the header names
  no supported language. The sign-in page always uses ``Accept-Language``.
- **Time zone:** Any IANA time zone, for example ``Europe/Berlin``. It applies
  to the displayed times and to the custom range of the period filters. Without
  a profile time zone, the UI uses the time zone of the browser.

Date and number formats always follow the browser locale, also when the UI
language differs.

The custom range sends local times in ``from`` and ``to`` and the IANA zone in
``tz``. The server reads the times in that zone, so a day in the range is one
calendar day of that zone, also on days with a daylight saving time change.

Overview
--------

.. figure:: /_static/fleet_ui/overview.webp
   :alt: Fleet overview with endpoint counts, firmware versions, telemetry activity, firmware updates, and operations health

   Overview of one site

The tiles count all, online, sleeping, and offline endpoints and open the
filtered endpoint list. **Anomalies** counts endpoints with a failed firmware
update, independent of their reachability. The widgets show these values:

- **Firmware versions:** The versions that endpoints report in ``/3/0/3``.
  **Over time** shows the share of each version as a stacked area chart.
- **Telemetry activity:** Stored values per minute over selectable time
  ranges (1 hour to 30 days) and the rate of the last 15 minutes.
- **Firmware updates:** Active and finished firmware updates.
- **Operations health:** The share of confirmed operations in the last 7 days.
- **Online rate:** The share of online and sleeping endpoints as a stacked
  area chart.
- **Fleet metrics:** Latest values of the last 7 days for each registered
  metric that has values, for example the battery level (``/3/0/9``), with
  median and threshold alerts.

A Celery beat task samples the fleet state and the firmware versions of each
active site every 15 minutes (``FLOWNEXUS_FLEET_SNAPSHOT_SECONDS``), so
**Online rate** and **Over time** stay empty until the first sample. Both
charts cover the last hour up to 30 days. Up to 24 hours, they show every
sample; 7 days use one sample per hour, 30 days one per 4 hours.

Endpoints
---------

- **Filter:** By status tile, firmware version, and name.
- **Export CSV:** Downloads the filtered list or the selection.
- **Move to site…:** Moves the selected endpoints to another site. It needs the
  Admin role in both sites, or a superuser.
- **New endpoints:** Join the default site when they register.

Endpoint Detail
---------------

.. figure:: /_static/fleet_ui/endpoint.webp
   :alt: Endpoint detail with status badges, registration and device cards, and latest values

   Endpoint detail during a firmware update

The header shows the reachability and an active firmware update.
**Start update…** and **Reboot** (Execute ``/3/0/4``) act on this endpoint.
The tabs are:

- **Overview:** Registration (``/1/0``), device information (``/3/0``), and the
  latest values of the application objects.
- **Firmware:** The reported version and the firmware updates of this
  endpoint.
- **Operations:** The reads, writes, and executes of this endpoint with their
  status.
- **LwM2M:** All resources of the endpoint. **Current** shows the last value of
  each resource, **History** every reported value. If the path filter names
  one integer, float, or boolean resource, **History** also shows a chart of
  its values in the selected period. A series of more than 200 values shows
  the mean (booleans: the last value) per time bucket.
- **Observations:** The LwM2M observations of the endpoint with attributes,
  status, and last notification. **Observe…** requests a new one and **Cancel…**
  removes one (see :ref:`lwm2m-observe`). The observation that a firmware update
  uses internally is not listed.

.. figure:: /_static/fleet_ui/lwm2m.webp
   :alt: LwM2M tab with the resources of objects 1 and 3 and Write and Execute buttons

   LwM2M tab, current values

In the LwM2M tab, **Write** and **Execute** open a dialog and queue an
operation. **Read** on an object instance and the read icon on a resource queue
a read without a dialog; **Read path…** also reads a path that the endpoint has
not reported yet. No action waits for the endpoint. The history icon opens the
reported values of the resource. Until the endpoint confirms, the row shows the
status of the operation. For a sleeping endpoint the operation waits for the
next wake-up, for an offline endpoint for the next registration (see
:ref:`dev-downlink`). When a read is confirmed, the table shows the new values.
The firmware object (``/5``) is not writable here; use firmware updates instead.

Operations
----------

The Operations page lists the reads, writes, and executes of all endpoints in
the site, newest first, with status, actor, and confirmation time. It also lists
reboots and the package URI writes (``/5/0/1``) of firmware updates.

Firmware
--------

.. figure:: /_static/fleet_ui/updates.webp
   :alt: Firmware updates tab with three updates in progress

   Active firmware updates

- **Images:** Firmware images that endpoints can update to. All sites share
  them; only superusers upload, delete, and restore images (max. 1 MB per
  image).
- **Updates:** Firmware updates of the site with status, target and previous
  version, and the reported result (``/5/0/5``). **Start update…** asks for
  one endpoint and an image; for a sleeping or offline endpoint the update
  starts at its next wake-up or registration. **Cancel…** stops an active
  update. Expand a row, here or in the **Firmware** tab of an endpoint, to see
  when the update reached each step, the LwM2M messages, and the failure
  reason. A step has no time if the endpoint did not report it. See
  :doc:`fota` for the lifecycle and failure handling.
- **Rollouts:** Not available yet.

Settings
--------

.. figure:: /_static/fleet_ui/settings.webp
   :alt: Settings members tab listing users with roles and access

   Members of a site

Settings needs the Admin role in the site.

- **Members:** Adds existing users to the site and sets their role.
  **Access** is **Fleet** or **Apps only**; with Apps only, the member sees only
  the customer apps of the site (see :doc:`/developer/customer_apps`).
- **API tokens:** Tokens for the public API of the site (see
  :doc:`/reference/public_api`). A token is shown only once.
- **Sites & Users:** Superusers only. Creates and renames sites and creates
  users.

Status Reference
----------------

.. list-table:: Endpoint reachability
   :header-rows: 1
   :widths: 25 75

   * - Status
     - Meaning
   * - Online
     - Registered and reachable now.
   * - Sleeping
     - Queue mode: requests wait until the next wake-up.
   * - Offline
     - The registration lifetime expired.
   * - Never registered
     - Known to flownexus, but never registered.

.. list-table:: Operation status (Read, Write, Execute)
   :header-rows: 1
   :widths: 25 75

   * - Status
     - Meaning
   * - Queued
     - Waits to be sent. Shown as **Waits for wake-up** or **Waits for
       registration** when the endpoint sleeps or is offline.
   * - Sending
     - Sent to the endpoint; flownexus waits for its response.
   * - Confirmed
     - The endpoint confirmed the operation.
   * - Failed
     - The endpoint rejected the operation, or it was not delivered after 3
       attempts.
   * - Unconfirmed
     - Sent, but the endpoint did not respond before the timeout. It may have
       applied the operation; check the reported value.
   * - Cancelled
     - Cancelled before it was sent.

.. list-table:: Observation status
   :header-rows: 1
   :widths: 25 75

   * - Status
     - Meaning
   * - Pending
     - The endpoint has not accepted the observation yet. Shown as **Waits for
       wake-up** or **Waits until online** when the endpoint sleeps or is
       offline.
   * - Active
     - The endpoint reports changes of the path.
   * - Failed
     - The endpoint rejected the observation or its attributes; the reason is
       shown. flownexus tries again after the next registration.

.. list-table:: Firmware update status
   :header-rows: 1
   :widths: 25 75

   * - Status
     - Meaning
   * - Pending
     - The package URI is about to be sent, or the update waits for the next
       wake-up.
   * - URI sent
     - The endpoint received the package URI (``/5/0/1``).
   * - Downloading
     - The endpoint downloads the image.
   * - Downloaded
     - Installation starts with Execute ``/5/0/2``.
   * - Installing
     - The endpoint installs the image and reboots.
   * - Succeeded
     - The endpoint reports the new version.
   * - Failed
     - The update failed; the reason is shown.
   * - Cancelled
     - A user cancelled the update.

Live Updates
------------

Pages update without a reload when data changes. If the connection is lost,
the top bar shows **Reconnecting…**; if it stays lost or the session expired,
it shows **Reload** (see :ref:`dev-live-updates`).
