from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client

from account.models import (
    Account,
    AccountAPIKey,
    AddressList,
    Community,
    CustomCredential,
    CustomCredentialRuleset,
    Customization,
    CustomPlatform,
)
from registry.models import HumanPointsConfig
from registry.weight_models import WeightConfiguration, WeightConfigurationItem
from scorer.config.gitcoin_passport_weights import GITCOIN_PASSPORT_WEIGHTS
from scorer_weighted.models import BinaryWeightedScorer, Scorer

pytestmark = pytest.mark.django_db

PASSWORD = "seed-test-password-do-not-print"
ADDRESS = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
PROVIDER_ID = "DeveloperList#PassportContributor#431b6d81"

SEEDED_MODELS = [
    WeightConfiguration,
    WeightConfigurationItem,
    HumanPointsConfig,
    get_user_model(),
    Account,
    AccountAPIKey,
    Scorer,
    BinaryWeightedScorer,
    Community,
    Customization,
    CustomPlatform,
    CustomCredentialRuleset,
    CustomCredential,
    AddressList,
]


@pytest.fixture
def staging_env(monkeypatch):
    monkeypatch.setenv("PASSPORT_ENVIRONMENT", "staging")
    monkeypatch.setenv("SEED_SUPERUSER_PASSWORD", PASSWORD)
    monkeypatch.setenv("SEED_ACCOUNT_ADDRESS", ADDRESS)


@pytest.fixture
def fresh_db():
    # registry/test/conftest.py activates a "v1" config for every test; a
    # fresh staging database has none.
    WeightConfiguration.objects.all().delete()


def run_seed(*args):
    out = StringIO()
    call_command("seed_staging", *args, stdout=out)
    return out.getvalue()


def counts():
    return {model.__name__: model.objects.count() for model in SEEDED_MODELS}


def test_seeds_what_the_system_tests_need(staging_env, fresh_db):
    output = run_seed("--i-know-this-is-staging")

    config = WeightConfiguration.objects.get(active=True)
    assert config.threshold == 20.0
    assert WeightConfigurationItem.get_active_weights() == {
        provider: float(weight) for provider, weight in GITCOIN_PASSPORT_WEIGHTS.items()
    }
    assert HumanPointsConfig.objects.count() == 10

    admin = get_user_model().objects.get(username="admin")
    assert admin.is_superuser and admin.is_staff
    assert admin.check_password(PASSWORD)

    account = Account.objects.get(address=ADDRESS.lower())
    api_key = AccountAPIKey.objects.get(account=account)
    assert api_key.historical_endpoint

    community = Community.objects.get(account=account)
    scorer = community.get_scorer()
    assert isinstance(scorer, BinaryWeightedScorer)
    assert scorer.threshold == 20
    assert scorer.weights["Discord"] == float(GITCOIN_PASSPORT_WEIGHTS["Discord"])

    customization = Customization.objects.get(path="customization")
    assert customization.scorer == community
    credential = CustomCredential.objects.get(customization=customization)
    assert credential.ruleset.provider_id == PROVIDER_ID
    assert credential.ruleset.definition["name"] == "PassportContributor"
    assert credential.platform.platform_type == "DEVEL"

    assert AddressList.objects.filter(name="Test1").exists()

    # The account UI routes the system tests call.
    response = Client().get("/account/customization/customization/")
    assert response.status_code == 200
    assert response.json()["key"] == "customization"
    response = Client().get(
        "/account/customization/credential/" + PROVIDER_ID.replace("#", "%23")
    )
    assert response.status_code == 200
    assert response.json()["ruleset"]["name"] == "PassportContributor"

    # The printed key authenticates as the seeded key.
    key = output.strip().splitlines()[-1]
    assert AccountAPIKey.objects.get_from_key(key) == api_key
    assert (
        f"Community id (TEST_API_SCORER_ID, TEST_UI_SCORER_ID): {community.id}"
        in output
    )
    assert "1Password" in output
    assert PASSWORD not in output


def test_second_run_changes_nothing_and_hides_the_key(staging_env, fresh_db):
    first = run_seed("--i-know-this-is-staging")
    before = counts()
    second = run_seed("--i-know-this-is-staging")

    assert counts() == before
    assert CustomCredentialRuleset.objects.filter(provider_id=PROVIDER_ID).count() == 1
    key = first.strip().splitlines()[-1]
    assert key not in second
    assert "1Password" not in second
    assert "already exists" in second
    assert PASSWORD not in first + second


def test_keeps_an_operator_activated_weight_config(staging_env):
    # The autouse fixture's "v1" stands in for a version activated in the admin.
    other = WeightConfiguration.objects.get(active=True)

    run_seed("--i-know-this-is-staging")

    assert WeightConfiguration.objects.get(active=True) == other
    assert WeightConfiguration.objects.filter(version="1", active=False).exists()


@pytest.mark.parametrize(
    "args, env",
    [
        pytest.param([], {}, id="no-flag"),
        pytest.param(
            ["--i-know-this-is-staging"], {"PASSPORT_ENVIRONMENT": None}, id="env-unset"
        ),
        pytest.param(
            ["--i-know-this-is-staging"],
            {"PASSPORT_ENVIRONMENT": "production"},
            id="env-prod",
        ),
        pytest.param(
            ["--i-know-this-is-staging"],
            {"SEED_SUPERUSER_PASSWORD": None},
            id="no-password",
        ),
        pytest.param(
            ["--i-know-this-is-staging"],
            {"SEED_ACCOUNT_ADDRESS": "0x123"},
            id="bad-address",
        ),
    ],
)
def test_refuses_without_the_guard(staging_env, fresh_db, monkeypatch, args, env):
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
    before = counts()

    with pytest.raises(CommandError, match="Refusing to seed"):
        run_seed(*args)

    assert counts() == before
