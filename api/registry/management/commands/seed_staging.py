"""
Seed a fresh staging database with the data the system tests need.

Run it once after `migrate` against the staging database, for example as a
Cloud Run job with `--args=manage.py,seed_staging,--i-know-this-is-staging`.
Every step is get-or-create, so running it again changes nothing.

Required environment:

- PASSPORT_ENVIRONMENT=staging: no Django setting tells staging from prod
  (both run with DEBUG off), so the job must say so explicitly.
- SEED_SUPERUSER_PASSWORD: password for the Django admin superuser. It is
  only read, never printed.
- SEED_ACCOUNT_ADDRESS (or --account-address): the system-test wallet that
  owns the test account.

Optional: SEED_SUPERUSER_USERNAME (default "admin"), SEED_SUPERUSER_EMAIL.
"""

import json
import os
import re
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from account.api import get_random_username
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
from scorer.config.gitcoin_passport_weights import (
    GITCOIN_PASSPORT_THRESHOLD,
    GITCOIN_PASSPORT_WEIGHTS,
)
from scorer_weighted.models import BinaryWeightedScorer, Scorer

ENVIRONMENT_VAR = "PASSPORT_ENVIRONMENT"
SUPERUSER_PASSWORD_VAR = "SEED_SUPERUSER_PASSWORD"
SUPERUSER_USERNAME_VAR = "SEED_SUPERUSER_USERNAME"
SUPERUSER_EMAIL_VAR = "SEED_SUPERUSER_EMAIL"
ACCOUNT_ADDRESS_VAR = "SEED_ACCOUNT_ADDRESS"

WEIGHT_CONFIG_VERSION = "1"
HUMAN_POINTS_FIXTURE = (
    Path(__file__).resolve().parents[2] / "fixtures" / "human_points_config.json"
)

API_KEY_NAME = "staging-system-tests"
COMMUNITY_NAME = "staging-system-tests"
CUSTOMIZATION_PATH = "customization"
CUSTOM_PLATFORM_NAME = "PassportDeveloper"
ADDRESS_LIST_NAME = "Test1"

# The system tests (system_tests/.env.example) look the ruleset up by this exact
# id. The definition that hashes to 431b6d81 is not in the code, so the
# condition below is a stand-in with the right name and the id is written
# directly. Re-saving the ruleset in the admin recomputes the id from this
# condition and breaks the lookup.
CUSTOM_PROVIDER_ID = "DeveloperList#PassportContributor#431b6d81"
CUSTOM_RULESET_DEFINITION = {
    "name": "PassportContributor",
    "condition": {
        "repository_contributor": {
            "repository": "passportxyz/passport",
            "threshold": 1,
        }
    },
}

ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class Command(BaseCommand):
    help = "Seed the staging database with the data the system tests need (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--i-know-this-is-staging",
            action="store_true",
            dest="i_know_this_is_staging",
            help=f"Required, together with {ENVIRONMENT_VAR}=staging.",
        )
        parser.add_argument(
            "--account-address",
            default=None,
            help=f"System-test wallet address. Defaults to ${ACCOUNT_ADDRESS_VAR}.",
        )

    def handle(self, *args, **options):
        if not options["i_know_this_is_staging"]:
            raise CommandError(
                "Refusing to seed: pass --i-know-this-is-staging to confirm the target."
            )
        environment = os.environ.get(ENVIRONMENT_VAR, "")
        if environment != "staging":
            raise CommandError(
                f"Refusing to seed: {ENVIRONMENT_VAR} must be 'staging' (got {environment!r})."
            )

        password = os.environ.get(SUPERUSER_PASSWORD_VAR, "")
        if not password:
            raise CommandError(
                f"Refusing to seed: {SUPERUSER_PASSWORD_VAR} is not set."
            )

        address = options["account_address"] or os.environ.get(ACCOUNT_ADDRESS_VAR, "")
        if not ADDRESS_RE.match(address):
            raise CommandError(
                f"Refusing to seed: --account-address or {ACCOUNT_ADDRESS_VAR} must be a 0x-prefixed 40-hex address."
            )
        # Sign-in stores the address as the SIWE message gives it; the system
        # tests lower-case theirs.
        address = address.lower()

        username = os.environ.get(SUPERUSER_USERNAME_VAR) or "admin"
        email = os.environ.get(SUPERUSER_EMAIL_VAR, "")

        # The key is printed only after the transaction commits, so a failed
        # run cannot show a key that was rolled back.
        with transaction.atomic():
            self._seed_weights()
            self._seed_human_points()
            self._seed_superuser(username, email, password)
            account = self._seed_account(address)
            new_key = self._seed_api_key(account)
            community = self._seed_community(account)
            customization = self._seed_customization(community)
            self._seed_custom_credential(customization)
            self._seed_address_list()

        self._log(
            f"Community id (TEST_API_SCORER_ID, TEST_UI_SCORER_ID): {community.id}"
        )
        if new_key:
            self.stdout.write(
                self.style.WARNING(
                    "\nNew API key (TEST_SCORER_API_KEY). It is shown once and cannot be "
                    "recovered: store it in 1Password under the staging system-tests "
                    "section now.\n"
                )
            )
            self.stdout.write(new_key)
        else:
            self._log(
                f"API key '{API_KEY_NAME}' already exists; it is not shown again. "
                "Revoke it in the admin and re-run to get a new one."
            )

    def _log(self, message):
        self.stdout.write(message)

    def _seed_weights(self):
        config, created = WeightConfiguration.objects.get_or_create(
            version=WEIGHT_CONFIG_VERSION,
            defaults={
                "threshold": float(GITCOIN_PASSPORT_THRESHOLD),
                "description": "Seeded by seed_staging from scorer/config/gitcoin_passport_weights.py",
            },
        )
        for provider, weight in GITCOIN_PASSPORT_WEIGHTS.items():
            WeightConfigurationItem.objects.get_or_create(
                weight_configuration=config,
                provider=provider,
                defaults={"weight": float(weight)},
            )

        active = WeightConfiguration.objects.filter(active=True).first()
        if active is None:
            config.active = True
            config.save(update_fields=["active"])
            self._log(f"Weight configuration v{config.version}: active")
        elif active.pk == config.pk:
            self._log(f"Weight configuration v{config.version}: already active")
        else:
            # An operator activated another version in the admin; keep it.
            self._log(
                f"Weight configuration v{config.version}: {'created' if created else 'exists'}, "
                f"left inactive because v{active.version} is active"
            )

    def _seed_human_points(self):
        # Not loaddata: the fixture has no primary keys and `action` is unique,
        # so a second load (or one after migration 0050 inserted the same rows)
        # fails.
        with open(HUMAN_POINTS_FIXTURE) as f:
            rows = json.load(f)
        created_count = 0
        for row in rows:
            fields = row["fields"]
            _, created = HumanPointsConfig.objects.get_or_create(
                action=fields["action"],
                defaults={"points": fields["points"], "active": fields["active"]},
            )
            created_count += int(created)
        self._log(f"Human points config: {created_count} of {len(rows)} created")

    def _seed_superuser(self, username, email, password):
        User = get_user_model()
        user = User.objects.filter(username=username).first()
        if user is None:
            User.objects.create_superuser(
                username=username, email=email, password=password
            )
            self._log(f"Superuser '{username}': created")
        else:
            # The password of an existing user is left as it is.
            self._log(f"Superuser '{username}': exists, unchanged")

    def _seed_account(self, address):
        account = Account.objects.filter(address=address).first()
        if account is None:
            user = get_user_model().objects.create_user(username=get_random_username())
            account = Account.objects.create(address=address, user=user)
            self._log(f"Account {address}: created")
        else:
            self._log(f"Account {address}: exists")
        return account

    def _seed_api_key(self, account):
        if AccountAPIKey.objects.filter(
            account=account, name=API_KEY_NAME, revoked=False
        ).exists():
            return None
        _, key = AccountAPIKey.objects.create_key(
            account=account,
            name=API_KEY_NAME,
            # The v2 history endpoint is part of the system tests.
            historical_endpoint=True,
        )
        return key

    def _seed_community(self, account):
        community = Community.objects.filter(
            account=account, name=COMMUNITY_NAME, deleted_at__isnull=True
        ).first()
        if community is not None:
            self._log(f"Community '{COMMUNITY_NAME}': exists")
            return community
        # The scorer is created only with the community, so a re-run leaves no
        # orphan scorer. Its weights and threshold default to the active
        # weight configuration seeded above.
        scorer = BinaryWeightedScorer.objects.create(type=Scorer.Type.WEIGHTED_BINARY)
        community = Community.objects.create(
            account=account,
            name=COMMUNITY_NAME,
            description="Staging system tests",
            scorer=scorer,
        )
        self._log(f"Community '{COMMUNITY_NAME}': created")
        return community

    def _seed_customization(self, community):
        customization, created = Customization.objects.get_or_create(
            path=CUSTOMIZATION_PATH,
            defaults={"scorer": community, "partner_name": "Staging system tests"},
        )
        self._log(
            f"Customization '{CUSTOMIZATION_PATH}': {'created' if created else 'exists'}"
        )
        return customization

    def _seed_custom_credential(self, customization):
        platform, _ = CustomPlatform.objects.get_or_create(
            name=CUSTOM_PLATFORM_NAME,
            defaults={
                "platform_type": CustomPlatform.PlatformType.DeveloperList,
                "display_name": "Passport Developer",
            },
        )

        ruleset = CustomCredentialRuleset.objects.filter(
            provider_id=CUSTOM_PROVIDER_ID
        ).first()
        if ruleset is None:
            # bulk_create skips save(), which would recompute provider_id.
            (ruleset,) = CustomCredentialRuleset.objects.bulk_create(
                [
                    CustomCredentialRuleset(
                        credential_type=CustomCredentialRuleset.CredentialType.DeveloperList,
                        definition=CUSTOM_RULESET_DEFINITION,
                        name=CUSTOM_RULESET_DEFINITION["name"],
                        provider_id=CUSTOM_PROVIDER_ID,
                    )
                ]
            )

        _, created = CustomCredential.objects.get_or_create(
            customization=customization,
            ruleset=ruleset,
            defaults={
                "platform": platform,
                "display_name": "Passport Contributor",
                "weight": Decimal("1"),
            },
        )
        self._log(
            f"Custom credential {CUSTOM_PROVIDER_ID}: {'created' if created else 'exists'}"
        )

    def _seed_address_list(self):
        _, created = AddressList.objects.get_or_create(name=ADDRESS_LIST_NAME)
        self._log(
            f"Address list '{ADDRESS_LIST_NAME}': {'created' if created else 'exists'}"
        )
