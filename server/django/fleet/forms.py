#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Forms of the fleet UI; the services check the same rules again."""

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm, UserCreationForm
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from api.models import ApiToken
from core.timezones import time_zone_names
from sensordata import services
from sensordata.models import Firmware, Site, SiteMembership, UserProfile

Role = SiteMembership.Role
TOKEN_EXPIRY_DAYS = (30, 90, 365)
DEFAULT_TOKEN_EXPIRY = "90"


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


class MemberForm(forms.Form):
    """Add a user to the current site, or change the role and access of a membership."""

    user = forms.ModelChoiceField(
        queryset=get_user_model().objects.none(),
        required=False,
        error_messages={"invalid_choice": gettext_lazy("Choose a user without a membership.")},
    )
    role = forms.ChoiceField(choices=Role.choices)
    fleet_access = forms.BooleanField(required=False)

    def __init__(self, *args, candidates=None, adding=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.adding = adding
        if candidates is not None:
            self.fields["user"].queryset = candidates

    def clean_user(self):
        user = self.cleaned_data.get("user")
        if self.adding and user is None:
            raise forms.ValidationError(_("Choose a user."))
        return user


class TokenForm(forms.Form):
    name = forms.CharField(
        max_length=ApiToken._meta.get_field("name").max_length,
        error_messages={"required": gettext_lazy("Enter what the token is used for.")},
    )
    scope = forms.ChoiceField(choices=ApiToken.Scope.choices, initial=ApiToken.Scope.READ)
    expires = forms.ChoiceField(
        choices=[(str(days), str(days)) for days in TOKEN_EXPIRY_DAYS] + [("", "")],
        required=False,
        initial=DEFAULT_TOKEN_EXPIRY,
    )

    def clean_expires(self):
        value = self.cleaned_data["expires"]
        return int(value) if value else None


class SiteForm(forms.ModelForm):
    class Meta:
        model = Site
        fields = ["name", "description"]

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if Site.objects.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError(_("A site with this name exists."))
        return name


class UserCreateForm(UserCreationForm):
    """Create a user with Django's password validators and an optional first membership."""

    email = forms.EmailField(required=False)
    site = forms.ModelChoiceField(queryset=Site.objects.filter(is_active=True), required=False)
    role = forms.ChoiceField(choices=Role.choices, initial=Role.VIEWER, required=False)
    fleet_access = forms.BooleanField(required=False)
    is_superuser = forms.BooleanField(required=False)

    class Meta(UserCreationForm.Meta):
        model = get_user_model()
        fields = ("username", "email")

    def clean_role(self):
        return self.cleaned_data.get("role") or Role.VIEWER


class MoveForm(forms.Form):
    """Move endpoints from one site to another."""

    source = forms.ModelChoiceField(
        queryset=Site.objects.filter(is_active=True),
        error_messages={"required": gettext_lazy("Choose the source site.")},
    )
    target = forms.ModelChoiceField(
        queryset=Site.objects.filter(is_active=True),
        error_messages={"required": gettext_lazy("Choose the destination site.")},
    )
    endpoints = forms.MultipleChoiceField(
        choices=(),
        error_messages={"required": gettext_lazy("Choose at least one endpoint.")},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Names are checked against the source in administration.move_endpoints.
        self.fields["endpoints"].valid_value = lambda value: bool(value)

    def clean(self):
        data = super().clean()
        source, target = data.get("source"), data.get("target")
        if target is not None and source == target:
            self.add_error("target", _("Choose a site other than the source."))
        return data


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
