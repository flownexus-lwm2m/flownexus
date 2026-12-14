#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Forms of the fleet UI; the services check the same rules again."""

from django import forms
from django.utils.translation import gettext as _

from sensordata import services
from sensordata.models import Firmware


class FirmwareUploadForm(forms.Form):
    """Upload a firmware image: the version the endpoint reports in 3/0/3 and the file."""

    version = forms.CharField(max_length=Firmware._meta.get_field("version").max_length)
    file = forms.FileField(allow_empty_file=True)

    def clean_version(self):
        version = self.cleaned_data["version"].strip()
        if any(char.isspace() for char in version):
            raise forms.ValidationError(_("The version cannot contain spaces."))
        existing = Firmware.objects.filter(version=version).first()
        if existing is not None and existing.is_deleted:
            raise forms.ValidationError(
                _("Version %(version)s exists as a deleted image. Restore it instead.")
                % {"version": version}
            )
        if existing is not None:
            raise forms.ValidationError(
                _("Version %(version)s already exists.") % {"version": version}
            )
        return version

    def clean_file(self):
        binary = self.cleaned_data["file"]
        if not binary.size:
            raise forms.ValidationError(_("The file is empty."))
        if binary.size > services.FIRMWARE_MAX_SIZE:
            raise forms.ValidationError(_("The file is larger than 1 MB."))
        return binary
