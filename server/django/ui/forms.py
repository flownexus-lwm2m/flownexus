#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Forms of the account page that every signed-in user opens."""

from django import forms
from django.conf import settings
from django.contrib.auth.forms import PasswordChangeForm
from django.utils.translation import gettext as _

from core.timezones import time_zone_names
from sensordata.models import UserProfile


class ProfilePasswordForm(PasswordChangeForm):
    def clean_new_password1(self):
        new = self.cleaned_data.get("new_password1")
        if new and self.user.check_password(new):
            raise forms.ValidationError(_("Choose a password you did not use here."))
        return new


class ProfilePreferencesForm(forms.ModelForm):
    """Language and time zone of the UI; empty values follow the browser."""

    language = forms.ChoiceField(required=False)
    time_zone = forms.ChoiceField(required=False)

    class Meta:
        model = UserProfile
        fields = ["language", "time_zone"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        browser = ("", _("Browser default"))
        self.fields["language"].choices = [browser, *settings.LANGUAGES]
        names = list(time_zone_names())
        current = self.instance.time_zone
        if current and current not in names:
            names.append(current)
        self.fields["time_zone"].choices = [browser, *((name, name) for name in names)]

    def clean_language(self):
        return self.cleaned_data["language"] or None

    def clean_time_zone(self):
        return self.cleaned_data["time_zone"] or None
