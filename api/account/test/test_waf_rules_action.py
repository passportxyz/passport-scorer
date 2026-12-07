import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory

from account.admin import AccountAPIKeyAdmin
from account.models import AccountAPIKey

pytestmark = pytest.mark.django_db


def get_action_names():
    request = RequestFactory().get("/admin/account/accountapikey/")
    request.user = type(
        "Superuser", (), {"is_active": True, "is_staff": True, "is_superuser": True}
    )()
    request.user.has_perm = lambda *args, **kwargs: True
    return set(AccountAPIKeyAdmin(AccountAPIKey, AdminSite()).get_actions(request))


def test_waf_rules_action_is_offered_by_default(settings):
    settings.WAF_RULES_UPLOAD_ENABLED = True

    assert "generate_waf_json_and_upload" in get_action_names()


def test_waf_rules_action_is_hidden_when_disabled(settings):
    settings.WAF_RULES_UPLOAD_ENABLED = False

    actions = get_action_names()

    assert "generate_waf_json_and_upload" not in actions
    assert "edit_selected" in actions
