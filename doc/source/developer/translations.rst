.. SPDX-License-Identifier: Apache-2.0
   Copyright (c) 2026 Jonas Remmert

.. _dev-translations:

Translations
============

The Django UI (``ui``, ``fleet``, ``core``, ``sensordata``) uses Django's
translation framework. English is the source language; German (``de``) is the
only catalog. For the user settings, see :doc:`../devices/fleet_ui`.

Catalogs and Language Selection
-------------------------------

- **Catalog:** One project catalog in
  ``server/django/locale/<lang>/LC_MESSAGES/django.po`` (``LOCALE_PATHS``).
  The compiled ``django.mo`` is committed, because the Django image has no
  GNU gettext.
- **Selection:** ``LocaleMiddleware`` selects the language from
  ``Accept-Language``. ``core.middleware.UserPreferencesMiddleware`` then
  activates the ``language`` of ``sensordata.UserProfile`` for signed-in users
  that have one.
- **JavaScript:** Scripts get their strings from the ``ui`` context processor
  through ``json_script`` (``ui_client_strings``), not from a ``djangojs``
  catalog.
- **Not translated:** API messages and OpenAPI help texts, log and audit
  messages, Django admin help texts, and customer app catalogs.

Workflow
--------

#. Mark each new user-facing string: ``gettext`` or ``gettext_lazy`` in Python,
   ``{% translate %}`` or ``{% blocktranslate %}`` in templates. Use
   ``context`` when one English word needs two translations (for example
   ``To`` in the period filter).
#. Run ``make translations``. It runs ``makemessages`` (without source
   locations and obsolete entries) and ``compilemessages``.
#. Translate the new entries in the ``.po`` file. Remove the ``fuzzy`` flag
   only after you check the text.
#. Run ``make translations`` again to compile, then
   ``make check-translations``.

Translations can be drafted by an LLM agent and are reviewed in the pull
request. Do not use an external translation service.

CI Check
--------

``make check-translations`` (``devtools/translations check``) is part of
``make checks`` and of the CI checks job. It needs GNU gettext and leaves the
working tree unchanged. It fails when:

- ``makemessages`` changes a catalog, so a marked string is missing or
  removed.
- A catalog has untranslated or fuzzy entries.
- ``msgfmt --check`` finds an error, for example a changed placeholder.
- The committed ``django.mo`` does not match its ``django.po``.

Terminology
-----------

- Keep LwM2M terms from the specification in English: Bootstrap,
  Registration, Lifetime, Binding, Queue Mode, Observe, Send, Object,
  Resource, Instance, Endpoint, Write, Execute, Package URI.
- Keep technical terms that are common in English: Firmware, Image, Update,
  Rollout, Dashboard, Token, Log, Coredump, Superuser, Admin, Operation
  (plural *Operations*).
- Do not translate device-provided names (LwM2M object and resource names)
  and native language names (``English``, ``Deutsch``).
- Keep placeholders (``%(name)s``, ``%%(count)s``, ``{name}``), HTML markup
  and plural forms exactly.
- German: address the user informally with lowercase *du* (*dein*, *dich*,
  *dir*). Use these terms: Standort (site), Default-Standort (default site),
  Mitglied (member), Betrachter, Bediener, Admin (roles), Flotte (fleet),
  Kunden-Apps (customer apps), Zeitraum (period), Aufwachen (wake-up),
  eingereiht (queued).

Add a Language
--------------

#. Add the language to ``LANGUAGES`` in ``core/settings.py``. No migration is
   necessary, because ``UserProfile.language`` reads its choices from the
   setting.
#. Create the catalog: ``mkdir -p server/django/locale/<lang>/LC_MESSAGES``,
   then run ``make translations``. The scripts use every directory in
   ``server/django/locale``.
#. Set the header (``Language``, ``Plural-Forms``), translate all entries,
   and pass ``make check-translations``.
