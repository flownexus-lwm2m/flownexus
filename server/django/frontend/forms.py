#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm, UserCreationForm

from sensordata.models import Endpoint, Firmware, FirmwareUpdate, Site, SiteMembership

User = get_user_model()

PERMISSION_LABELS = {
    "can_view_overview": "Overview",
    "can_view_firmware": "Firmware",
    "can_view_data_analysis": "Data",
    "can_manage_firmware": "Manage firmware",
    "can_perform_operations": "Perform operations",
}


class TablerBoundField(forms.BoundField):
    def build_widget_attrs(self, attrs, widget=None):
        widget = widget or self.field.widget
        if not widget.is_hidden and "class" not in widget.attrs:
            if isinstance(widget, forms.CheckboxInput):
                css_class = "form-check-input"
            elif isinstance(widget, forms.Select):
                css_class = "form-select"
            else:
                css_class = "form-control"
            attrs = {"class": css_class, **attrs}
        return super().build_widget_attrs(attrs, widget)


class TablerFormMixin:
    bound_field_class = TablerBoundField


class GlobalAdminUserCreationForm(TablerFormMixin, UserCreationForm):
    email = forms.EmailField(required=False)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email", "password1", "password2")

    def save(self, commit: bool = True):
        user = super().save(commit=False)
        user.email = self.cleaned_data.get("email", "")
        if commit:
            user.save()
        return user


class SiteMembershipCreateForm(TablerFormMixin, forms.ModelForm):
    user = forms.ModelChoiceField(queryset=User.objects.order_by("username"))
    site = forms.ModelChoiceField(queryset=Site.objects.filter(is_active=True).order_by("name"))

    class Meta:
        model = SiteMembership
        fields = ["user", "site", "role", *PERMISSION_LABELS]
        labels = PERMISSION_LABELS

    def save(self, commit: bool = True):
        membership = super().save(commit=False)
        membership._explicit_permission_fields = set(membership.PERMISSION_FIELDS)
        if commit:
            membership.save()
        return membership


class SiteMembershipUpdateForm(TablerFormMixin, forms.ModelForm):
    class Meta:
        model = SiteMembership
        fields = ["role", *PERMISSION_LABELS]
        labels = PERMISSION_LABELS


class SiteCreateForm(TablerFormMixin, forms.ModelForm):
    class Meta:
        model = Site
        fields = ["name", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}


class DeviceAssignmentForm(TablerFormMixin, forms.Form):
    endpoint = forms.ModelChoiceField(
        queryset=Endpoint.objects.filter(site__isnull=True).order_by("endpoint"),
        label="Unassigned device",
    )
    site = forms.ModelChoiceField(queryset=Site.objects.filter(is_active=True).order_by("name"))


class DeviceTransferForm(TablerFormMixin, forms.Form):
    site = forms.ModelChoiceField(
        queryset=Site.objects.filter(is_active=True).order_by("name"), label="Destination site"
    )


class BulkDeviceAssignmentForm(TablerFormMixin, forms.Form):
    endpoints = forms.ModelMultipleChoiceField(
        queryset=Endpoint.objects.filter(site__isnull=True).order_by("endpoint"),
        widget=forms.SelectMultiple(attrs={"size": 15}),
        label="Unassigned devices",
    )
    site = forms.ModelChoiceField(queryset=Site.objects.filter(is_active=True).order_by("name"))


class FirmwareUploadForm(TablerFormMixin, forms.ModelForm):
    class Meta:
        model = Firmware
        fields = ["version", "binary"]
        widgets = {
            "version": forms.TextInput(attrs={"placeholder": "v1.0.0"}),
            "binary": forms.FileInput,
        }


class FirmwareUpdateForm(TablerFormMixin, forms.ModelForm):
    class Meta:
        model = FirmwareUpdate
        fields = ["endpoint", "firmware"]


class ProfilePasswordChangeForm(TablerFormMixin, PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["old_password"].label = "Current Password"
        self.fields["new_password1"].label = "New Password"
        self.fields["new_password2"].label = "Confirm New Password"
