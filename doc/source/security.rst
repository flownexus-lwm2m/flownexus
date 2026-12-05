.. _security:

Security
========

This chapter documents security defaults and trade-offs in the single-host
production deployment that operators may want to adjust.

.. note::

   This chapter is a work in progress. Additional topics (deploy user
   privileges, Lightweight M2M (LwM2M) transport security, firmware endpoint
   access, firewall rules, and off-host audit log shipping) will be added in
   future revisions.

SSH Port Forwarding for Log Access
----------------------------------

The Ansible playbook enables scoped Secure Shell (SSH) local port forwarding
for the deploy user by default so operators can inspect VictoriaLogs without
exposing a public log endpoint.

Default Configuration
.....................

When ``flownexus_manage_ssh_observability`` is ``true`` (default), the playbook
writes ``/etc/ssh/sshd_config.d/99-flownexus-observability.conf``:

.. code-block:: text

   Match User flownexus
       AllowTcpForwarding local
       PermitOpen 127.0.0.1:9430
   Match All

This drop-in overrides a global ``AllowTcpForwarding no`` only for
``flownexus_user`` and restricts forwarding to the localhost read-only nginx
observability proxy on ``127.0.0.1:9430``. The trailing ``Match All`` keeps
subsequent global directives in ``/etc/ssh/sshd_config`` outside the ``Match``
block.

Hardening Options
.................

Set ``flownexus_manage_ssh_observability: false`` in your Ansible inventory to
stop the playbook from managing the drop-in, then remove
``/etc/ssh/sshd_config.d/99-flownexus-observability.conf`` and reload ``ssh``
if the file already exists on the host.

Operators who want stricter separation can use one of these alternatives:

- **Dedicated read-only SSH user:** Create a separate unprivileged user (for
  example ``flownexus-obs``) with ``/usr/sbin/nologin`` as its shell, no
  ``sudo`` access, and its own ``authorized_keys``. Restrict its ``Match User``
  block to ``AllowTcpForwarding local``, ``PermitOpen 127.0.0.1:9430``,
  ``PermitTTY no``, ``AllowAgentForwarding no``, and ``X11Forwarding no``,
  while keeping ``AllowTcpForwarding no`` for ``flownexus``.
- **External log sink:** Configure Vector to ship operational and audit logs to
  an external log server instead of querying local VictoriaLogs over SSH.
  FlowNexus does not enable this by default because the default deployment is
  self-contained on a single Virtual Private Server (VPS).
- **Outbound tunnel or private mesh:** Expose the localhost read-only proxy
  through an outbound tunnel or private mesh network (such as Cloudflare
  Tunnel, Tailscale, or WireGuard) with identity-based access control instead
  of SSH port forwarding.
