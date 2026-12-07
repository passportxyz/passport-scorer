import codecs
import csv
import json
from math import exp
from operator import ge

import boto3
import requests
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.forms import BaseInlineFormSet
from django.http import HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import now
from django_ace import AceWidget
from rest_framework_api_key.admin import APIKeyAdmin

from scorer.cloud_run import run_job
from scorer.scorer_admin import ScorerModelAdmin
from scorer_weighted.models import Scorer

from .models import (
    Account,
    AccountAPIKey,
    AddressList,
    AddressListMember,
    AllowList,
    AnalysisRateLimits,
    Community,
    CustomCredential,
    CustomCredentialRuleset,
    Customization,
    CustomPlatform,
    EmbedSectionHeader,
    EmbedSectionOrder,
    EmbedStampPlatform,
    FeaturedCampaign,
    IncludedChainId,
    RateLimits,
)


@admin.register(Account)
class AccountAdmin(ScorerModelAdmin):
    list_display = ("id", "address", "user")
    search_fields = ("address", "user__username")
    raw_id_fields = ("user",)


@admin.action(description="Recalculate scores", permissions=["change"])
def recalculate_scores(modeladmin, request, queryset):
    community_ids = [str(id) for id in queryset.values_list("id", flat=True)]

    if settings.RESCORE_CLOUD_RUN_JOB:
        try:
            operation = run_job(
                settings.RESCORE_CLOUD_RUN_JOB,
                ["--community-ids", ",".join(community_ids)],
            )
        # KeyError/ValueError: the metadata server or Run API answered
        # without the expected JSON.
        except (requests.RequestException, KeyError, ValueError) as e:
            modeladmin.message_user(
                request,
                f"Could not start the rescore job: {e}",
                level=messages.ERROR,
            )
            return
        modeladmin.message_user(
            request,
            f"Submitted {len(community_ids)} communities for recalculation with operation {operation}",
        )
        return

    queue_url = settings.RESCORE_QUEUE_URL

    if queue_url == "":
        modeladmin.message_user(
            request,
            "Please set the RESCORE_QUEUE_URL environment variable to the URL of the SQS queue to use for rescoring"
            " (or RESCORE_CLOUD_RUN_JOB to the Cloud Run job on Google Cloud).",
            level=messages.ERROR,
        )
        return

    # Create SQS client
    sqs = boto3.client("sqs", region_name="us-west-2")

    # Send message to SQS queue
    response = sqs.send_message(
        QueueUrl=queue_url,
        MessageAttributes={
            "type": {"DataType": "String", "StringValue": "rescore"},
        },
        MessageBody=(",".join(community_ids)),
    )

    modeladmin.message_user(
        request,
        f"Submitted {len(community_ids)} communities for recalculation with message id {response['MessageId']}",
    )


@admin.register(Community)
class CommunityAdmin(ScorerModelAdmin):
    list_display = (
        "id",
        "name",
        "created_at",
        "description",
        "account",
        "scorer_link",
        "use_case",
        "human_points_program",
        "deleted_at",
    )
    raw_id_fields = ("account", "scorer")
    search_fields = (
        "id__exact",
        "name",
        "description",
        "account__address",
        "created_at",
        "deleted_at",
    )
    readonly_fields = ("scorer_link",)
    list_filter = ("human_points_program",)
    actions = [recalculate_scores]
    inlines = []

    def scorer_link(self, obj):
        # To add additional scorer types, just look at the URL on_delete
        # the edit page for the scorer type to get the category and field
        match obj.scorer.type:
            case Scorer.Type.WEIGHTED:
                category = "scorer_weighted"
                field = "weightedscorer"
            case Scorer.Type.WEIGHTED_BINARY | _:
                category = "scorer_weighted"
                field = "binaryweightedscorer"

        href = reverse(
            f"admin:{category}_{field}_change",
            args=[obj.get_scorer().pk],
        )
        return mark_safe(f'<a href="{href}">Scorer #{obj.scorer.id}</a>')

    scorer_link.short_description = "Scorer Link"


@admin.register(AccountAPIKey)
class AccountAPIKeyAdmin(APIKeyAdmin):
    raw_id_fields = ("account",)
    search_fields = (
        "id",
        "name",
        "prefix",
        "rate_limit",
        "analysis_rate_limit",
        "embed_rate_limit",
        "account__user__username",
        "account__address",
    )

    list_display = (
        "name",
        "account",
        "rate_limit_display",
        "analysis_rate_limit_display",
        "embed_rate_limit_display",
        "created",
        "revoked",
    )

    # Step 1: Define the edit action function
    def edit_selected(modeladmin, request, queryset):
        if queryset.count() != 1:
            modeladmin.message_user(
                request, "Please select exactly one row to edit.", level=messages.ERROR
            )
            return

        selected_instance = queryset.first()
        return HttpResponseRedirect(
            reverse(
                f"admin:{selected_instance._meta.app_label}_{selected_instance._meta.model_name}_change",
                args=(selected_instance.id,),
            )
        )

    # Step 3: Customize the action's display name in the dropdown menu
    edit_selected.short_description = "Edit selected row"

    def generate_statements(self, api_keys_list):
        statements = [
            {
                "ByteMatchStatement": {
                    "SearchString": f"{api_key.prefix}.",
                    "FieldToMatch": {"SingleHeader": {"Name": "x-api-key"}},
                    "TextTransformations": [{"Priority": 0, "Type": "NONE"}],
                    "PositionalConstraint": "STARTS_WITH",
                }
            }
            for api_key in api_keys_list
        ]
        return statements

    def upload_to_s3(self, json_input, filename):
        S3_BUCKET_NAME = settings.S3_BUCKET_WAF
        try:
            s3_client = boto3.client("s3")
            s3_client.put_object(
                Bucket=S3_BUCKET_NAME,
                Key=filename,
                Body=json_input,
                ContentType="application/json",
            )
            return True
        except Exception as e:
            print(f"Failed to upload to S3: {e}")
            raise

    def manage_revoked_or_expired_waf_rule(self, name, priority, file_name):
        # [BLOCK] Create rule for the revoked & expired keys
        ###################################################################################
        revoked_or_expired_keys = AccountAPIKey.objects.filter(
            revoked=True  # Revoked keys
        ) | AccountAPIKey.objects.filter(
            expiry_date__isnull=False,  # Ensure expiry_date is set
            expiry_date__lte=now(),  # Expiry date is in the past
        )

        revoked_or_expired_waf_rule = {}
        if len(revoked_or_expired_keys) > 0:
            revoked_or_expired_statements = self.generate_statements(
                revoked_or_expired_keys
            )
            if len(revoked_or_expired_statements) == 1:
                revoked_or_expired_condition = revoked_or_expired_statements[0]
            else:
                revoked_or_expired_condition = {
                    "OrStatement": {"Statements": revoked_or_expired_statements}
                }

            revoked_or_expired_waf_rule = {
                "Name": name,
                "Priority": priority,
                "Action": {
                    "Block": {
                        "CustomResponse": {
                            "ResponseCode": 401,
                            "CustomResponseBodyKey": "InvalidApiKey",
                        }
                    }
                },
                "Statement": revoked_or_expired_condition,
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                    "MetricName": name,
                },
            }

        revoked_or_expired_waf_json = json.dumps(revoked_or_expired_waf_rule, indent=3)
        self.upload_to_s3(revoked_or_expired_waf_json, file_name)

    def manage_analysis_unlimited_waf_rule(self, name, priority, label, file_name):
        # [ALLOW] Create rule for the analysis unlimited keys
        ###################################################################################
        analysis_unlimited_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            analysis_rate_limit__isnull=True,  # Unlimited rate limit
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            analysis_rate_limit__isnull=True,  # Unlimited rate limit
        )

        analysis_unlimited_waf_rule = {}
        if len(analysis_unlimited_keys) > 0:
            analysis_unlimited_statements = self.generate_statements(
                analysis_unlimited_keys
            )
            if len(analysis_unlimited_statements) == 1:
                analysis_api_key_condition = analysis_unlimited_statements[0]
            else:
                analysis_api_key_condition = {
                    "OrStatement": {"Statements": analysis_unlimited_statements}
                }
            analysis_unlimited_waf_rule = {
                "Name": name,
                "Priority": priority,
                "Action": {"Count": {}},
                "RuleLabels": [{"Name": label}],
                "Statement": {
                    "AndStatement": {
                        "Statements": [
                            {
                                "ByteMatchStatement": {
                                    "FieldToMatch": {"UriPath": {}},
                                    "PositionalConstraint": "STARTS_WITH",
                                    "SearchString": "/passport/analysis/",
                                    "TextTransformations": [
                                        {"Priority": 0, "Type": "NONE"}
                                    ],
                                },
                            },
                            analysis_api_key_condition,
                        ]
                    }
                },
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                    "MetricName": name,
                },
            }
        analysis_unlimited_waf_json = json.dumps(analysis_unlimited_waf_rule, indent=3)
        self.upload_to_s3(analysis_unlimited_waf_json, file_name)

    def manage_analyisis_tier_waf_rule(
        self, api_keys, name, priority, label, file_name
    ):
        analysis_tier_waf_rule = {}
        if len(api_keys) > 0:
            analysis_statements = self.generate_statements(api_keys)
            if len(analysis_statements) == 1:
                analysis_condition = analysis_statements[0]
            else:
                analysis_condition = {
                    "OrStatement": {"Statements": analysis_statements}
                }
            analysis_tier_waf_rule = {
                "Name": name,
                "Priority": priority,
                "Action": {"Count": {}},
                "RuleLabels": [{"Name": label}],
                "Statement": {
                    "AndStatement": {
                        "Statements": [
                            {
                                # Match /passport/analysis/ path
                                "ByteMatchStatement": {
                                    "FieldToMatch": {"UriPath": {}},
                                    "PositionalConstraint": "STARTS_WITH",
                                    "SearchString": "/passport/analysis/",
                                    "TextTransformations": [
                                        {"Priority": 0, "Type": "NONE"}
                                    ],
                                }
                            },
                            # Match valid API keys
                            analysis_condition,
                        ]
                    }
                },
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                    "MetricName": name,
                },
            }
        analysis_tier_waf_json = json.dumps(analysis_tier_waf_rule, indent=3)
        self.upload_to_s3(analysis_tier_waf_json, file_name)

    def manage_unlimited_waf_rule(
        self, name, priority, label, file_name, extra_keys=[]
    ):
        # [ALLOW] Create rule for the unlimited keys
        ###################################################################################
        active_unlimited_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            rate_limit__isnull=True,  # Unlimited rate limit
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            rate_limit__isnull=True,  # Unlimited rate limit
        )
        active_unlimited_waf_rule = {}
        if len(active_unlimited_keys) > 0:
            active_unlimited_statements = self.generate_statements(
                active_unlimited_keys
            )
            if len(active_unlimited_statements) + len(extra_keys) == 1:
                active_unlimited_condition = active_unlimited_statements[0]
            else:
                active_unlimited_condition = {
                    "OrStatement": {
                        "Statements": active_unlimited_statements
                        + [
                            {
                                "ByteMatchStatement": {
                                    "SearchString": ekey,
                                    "FieldToMatch": {
                                        "SingleHeader": {"Name": "x-api-key"}
                                    },
                                    "TextTransformations": [
                                        {"Priority": 0, "Type": "NONE"}
                                    ],
                                    "PositionalConstraint": "EXACTLY",
                                }
                            }
                            for ekey in extra_keys
                        ]
                    }
                }

            active_unlimited_waf_rule = {
                "Name": name,
                "Priority": priority,
                "Action": {"Count": {}},
                "RuleLabels": [{"Name": label}],
                "Statement": {
                    "AndStatement": {
                        "Statements": [
                            {
                                "OrStatement": {
                                    "Statements": [
                                        {
                                            "RegexMatchStatement": {
                                                "RegexString": "^/registry/(score|stamp|signing-message)",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {"Priority": 0, "Type": "NONE"}
                                                ],
                                            }
                                        },
                                        {
                                            "ByteMatchStatement": {
                                                "SearchString": "/registry/submit-passport",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {"Priority": 0, "Type": "NONE"}
                                                ],
                                                "PositionalConstraint": "STARTS_WITH",
                                            }
                                        },
                                        {
                                            "ByteMatchStatement": {
                                                "SearchString": "/v2/",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {
                                                        "Priority": 0,
                                                        "Type": "NONE",
                                                    }
                                                ],
                                                "PositionalConstraint": "STARTS_WITH",
                                            }
                                        },
                                    ]
                                }
                            },
                            active_unlimited_condition,
                        ]
                    }
                },
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                    "MetricName": name,
                },
            }
        active_unlimited_waf_json = json.dumps(active_unlimited_waf_rule, indent=3)
        self.upload_to_s3(active_unlimited_waf_json, file_name)

    def manage_tier_waf_rule(self, api_keys, name, priority, label, file_name):
        tier_waf_rule = {}
        if len(api_keys) > 0:
            tier_statements = self.generate_statements(api_keys)
            if len(tier_statements) == 1:
                tier_condition = tier_statements[0]
            else:
                tier_condition = {"OrStatement": {"Statements": tier_statements}}

            tier_waf_rule = {
                "Name": name,
                "Priority": priority,
                "Action": {"Count": {}},
                "RuleLabels": [{"Name": label}],
                "Statement": {
                    "AndStatement": {
                        "Statements": [
                            {
                                "OrStatement": {
                                    "Statements": [
                                        {
                                            "RegexMatchStatement": {
                                                "RegexString": "^/registry/(score|stamp|signing-message)",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {"Priority": 0, "Type": "NONE"}
                                                ],
                                            }
                                        },
                                        {
                                            "ByteMatchStatement": {
                                                "SearchString": "/registry/submit-passport",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {"Priority": 0, "Type": "NONE"}
                                                ],
                                                "PositionalConstraint": "STARTS_WITH",
                                            }
                                        },
                                        {
                                            "ByteMatchStatement": {
                                                "SearchString": "/v2/",
                                                "FieldToMatch": {"UriPath": {}},
                                                "TextTransformations": [
                                                    {
                                                        "Priority": 0,
                                                        "Type": "NONE",
                                                    }
                                                ],
                                                "PositionalConstraint": "STARTS_WITH",
                                            }
                                        },
                                    ]
                                }
                            },
                            tier_condition,
                        ]
                    }
                },
                "VisibilityConfig": {
                    "SampledRequestsEnabled": True,
                    "CloudWatchMetricsEnabled": True,
                    "MetricName": name,
                },
            }
        tier_waf_json = json.dumps(tier_waf_rule, indent=3)
        self.upload_to_s3(tier_waf_json, file_name)

    @admin.action(description="[All] Generate and Upload WAF Rules to S3")
    def generate_waf_json_and_upload(self, request, queryset=None):
        # [BLOCK] Create rule for the revoked & expired keys
        ###################################################################################
        self.manage_revoked_or_expired_waf_rule(
            name="Expired-RevokedKeys",
            priority=103,
            file_name="0103_revoked_or_expired_waf_rule.json",
        )

        # [ALLOW] Create rule for the analysis unlimited keys
        ###################################################################################
        self.manage_analysis_unlimited_waf_rule(
            name="Analysis-Unlimited-Label",
            priority=104,
            label="AnalysisUnlimited",
            file_name="0104_analysis_unlimited_label_rule.json",
        )

        # [BLOCK] Analysis tier 3 keys
        ###################################################################################
        analysis_tier_3_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            analysis_rate_limit=AnalysisRateLimits.TIER_3.value,
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            analysis_rate_limit=AnalysisRateLimits.TIER_3.value,
        )
        self.manage_analyisis_tier_waf_rule(
            api_keys=analysis_tier_3_keys,
            name="Analysis-Tier-3-Label",
            priority=105,
            label="AnalysisTier3",
            file_name="0105_analysis_tier_3_label_rule.json",
        )

        # [BLOCK] Analysis tier 2 keys
        ###################################################################################
        analysis_tier_2_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            analysis_rate_limit=AnalysisRateLimits.TIER_2.value,
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            analysis_rate_limit=AnalysisRateLimits.TIER_2.value,
        )
        self.manage_analyisis_tier_waf_rule(
            api_keys=analysis_tier_2_keys,
            name="Analysis-Tier-2-Label",
            priority=107,
            label="AnalysisTier2",
            file_name="0107_analysis_tier_2_label_rule.json",
        )

        # [ALLOW] Create rule for the unlimited keys
        ###################################################################################
        self.manage_unlimited_waf_rule(
            name="UnlimitedKeys",
            priority=110,
            label="Unlimited",
            file_name="0110_unlimited_label_rule.json",
            extra_keys=["DEMO_API_KEY"],
        )

        # Create rule for the Tier 3 keys
        ###################################################################################
        tier_3_api_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            rate_limit=RateLimits.TIER_3.value,
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            rate_limit=RateLimits.TIER_3.value,
        )

        self.manage_tier_waf_rule(
            api_keys=tier_3_api_keys,
            name="Tier-3-Label",
            priority=111,
            label="Tier3",
            file_name="0111_tier_3_label_rule.json",
        )

        # [BLOCK] Analysis tier 2 keys
        ###################################################################################
        tier_2_api_keys = AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__isnull=True,  # No expiry date
            rate_limit=RateLimits.TIER_2.value,
        ) | AccountAPIKey.objects.filter(
            revoked=False,  # Not revoked
            expiry_date__gt=now(),  # Expiry date is in the future
            rate_limit=RateLimits.TIER_2.value,
        )
        self.manage_tier_waf_rule(
            api_keys=tier_2_api_keys,
            name="Tier-2-Label",
            priority=113,
            label="Tier2",
            file_name="0113_tier_2_label_rule.json",
        )

        self.message_user(
            request,
            "WAF rules have been generated and uploaded to S3 successfully.",
            level=messages.SUCCESS,
        )

    actions = [edit_selected, generate_waf_json_and_upload]

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not settings.WAF_RULES_UPLOAD_ENABLED:
            actions.pop("generate_waf_json_and_upload", None)
        return actions


class APIKeyPermissionsAdmin(ScorerModelAdmin):
    list_display = (
        "id",
        "submit_passports",
        "read_scores",
        "create_scorers",
        "historical_endpoint",
        "linked_wallet_breakdown",
    )


svg_widget = AceWidget(
    mode="svg",
    theme=None,  # try for example "twilight"
    wordwrap=False,
    width="500px",
    height="300px",
    minlines=None,
    maxlines=None,
    showprintmargin=True,
    showinvisibles=False,
    usesofttabs=True,
    tabsize=None,
    fontsize=None,
    toolbar=True,
    readonly=False,
    showgutter=True,  # To hide/show line numbers
    behaviours=True,  # To disable auto-append of quote when quotes are entered
)
xml_widget = AceWidget(
    mode="xml",
    theme=None,  # try for example "twilight"
    wordwrap=False,
    width="500px",
    height="300px",
    minlines=None,
    maxlines=None,
    showprintmargin=True,
    showinvisibles=False,
    usesofttabs=True,
    tabsize=None,
    fontsize=None,
    toolbar=True,
    readonly=False,
    showgutter=True,  # To hide/show line numbers
    behaviours=True,  # To disable auto-append of quote when quotes are entered
)


class CustomizationForm(forms.ModelForm):
    class Meta:
        model = Customization
        widgets = {
            "logo_image": svg_widget,
            # "logo_background": xml_widget,
            "logo_caption": xml_widget,
            "body_main_text": xml_widget,
            "body_sub_text": xml_widget,
        }
        fields = "__all__"


class AllowListInline(admin.TabularInline):
    model = AllowList
    extra = 0
    classes = ["collapse"]


class IncludedChainIdInline(admin.TabularInline):
    model = IncludedChainId
    extra = 0
    classes = ["collapse"]


class CustomCredentialInline(admin.TabularInline):
    model = CustomCredential
    extra = 0
    classes = ["collapse"]


@admin.register(EmbedSectionHeader)
class EmbedSectionHeaderAdmin(ScorerModelAdmin):
    """Admin for global embed section headers"""

    list_display = ["id", "name"]
    search_fields = ["name"]


class EmbedSectionOrderInline(admin.TabularInline):
    model = EmbedSectionOrder
    extra = 0
    fields = ["section", "order"]
    autocomplete_fields = ["section"]
    verbose_name = "embed section"
    verbose_name_plural = "Embed Sections"
    classes = ["collapse"]


class EmbedStampPlatformFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if not hasattr(self, "instance") or not self.instance.pk:
            return

        # Get sections already saved in the database for this customization
        valid_section_ids = set(
            EmbedSectionOrder.objects.filter(customization=self.instance).values_list(
                "section_id", flat=True
            )
        )

        # Check POST data for sections being added or deleted in the same save
        if self.data:
            prefix = "embed_section_orders"
            total_forms_key = f"{prefix}-TOTAL_FORMS"
            if total_forms_key in self.data:
                try:
                    total = int(self.data.get(total_forms_key, 0))
                    for i in range(total):
                        section_key = f"{prefix}-{i}-section"
                        delete_key = f"{prefix}-{i}-DELETE"
                        section_id = self.data.get(section_key)
                        is_deleted = self.data.get(delete_key) == "on"
                        if section_id:
                            try:
                                sid = int(section_id)
                                if is_deleted:
                                    valid_section_ids.discard(sid)
                                else:
                                    valid_section_ids.add(sid)
                            except (ValueError, TypeError):
                                pass
                except (ValueError, TypeError):
                    pass

        for form in self.forms:
            if form.cleaned_data and not form.cleaned_data.get("DELETE", False):
                section = form.cleaned_data.get("section")
                if section and section.id not in valid_section_ids:
                    form.add_error(
                        "section",
                        f'Section "{section.name}" must be added to Embed Sections first.',
                    )


class EmbedStampPlatformInline(admin.TabularInline):
    model = EmbedStampPlatform
    formset = EmbedStampPlatformFormSet
    extra = 0
    fields = ["section", "platform", "order"]
    autocomplete_fields = ["section", "platform"]
    verbose_name = "embed platform"
    verbose_name_plural = "Embed Platforms"
    classes = ["collapse"]


@admin.register(Customization)
class CustomizationAdmin(ScorerModelAdmin):
    form = CustomizationForm
    raw_id_fields = ["scorer"]
    inlines = [
        AllowListInline,
        CustomCredentialInline,
        IncludedChainIdInline,
        EmbedSectionOrderInline,
        EmbedStampPlatformInline,
    ]
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "path",
                    "partner_name",
                    "scorer_panel_title",
                    "scorer_panel_text",
                    "scorer",
                    "use_custom_dashboard_panel",
                    "custom_dashboard_panel_title",
                    "show_explanation_panel",
                ],
            },
        ),
        (
            "TopNav Configuration",
            {
                "classes": ["collapse"],
                "fields": [
                    "show_in_top_nav",
                    "nav_order",
                    "nav_logo",
                ],
                "description": "Configure whether and how this dashboard appears in the TopNav component",
            },
        ),
        (
            "Colors",
            {
                "classes": ["collapse"],
                "fields": [
                    "customization_background_1",
                    "customization_background_2",
                    "customization_foreground_1",
                    "customization_foreground_2",
                    "customization_background_3",
                ],
            },
        ),
        (
            "Logo",
            {
                "classes": ["collapse"],
                "fields": ["logo_background", "logo_image", "logo_caption"],
            },
        ),
        (
            "Body",
            {
                "classes": ["collapse"],
                "fields": [
                    "body_action_text",
                    "body_action_url",
                    "body_main_text",
                    "body_sub_text",
                    "button_action_type",
                    "body_display_info_tooltip",
                    "body_info_tooltip_text",
                ],
            },
        ),
    ]

    list_display = [
        "display",
        "id",
        "path",
        "show_in_top_nav",
        "nav_order",
        "use_custom_dashboard_panel",
        "scorer",
        "show_explanation_panel",
    ]

    @admin.display(ordering="id")
    def display(self, obj):
        return f"{obj.id} - {obj.path}"

    def save_model(self, request, obj, form, change):
        # Perform your validation logic
        if "validate_something" in request.POST:
            # Perform some validation...
            pass
        super().save_model(request, obj, form, change)


class AddressListMemberInline(admin.TabularInline):
    model = AddressListMember
    extra = 0


class AddressListCsvImportForm(forms.Form):
    list = forms.ModelChoiceField(queryset=AddressList.objects.all(), required=True)
    csv_file = forms.FileField()


@admin.register(AddressList)
class AddressListAdmin(ScorerModelAdmin):
    list_display = ["name", "address_count"]
    inlines = [AddressListMemberInline]
    change_list_template = "account/addresslist_changelist.html"

    def get_readonly_fields(self, request, obj=None):
        # This makes name read-only after creation, but editable during creation
        if obj:
            return ["name"]
        else:
            return []

    def address_count(self, obj):
        return obj.addresses.count()

    def get_urls(self):
        return [
            path("import-csv/", self.import_csv),
        ] + super().get_urls()

    def import_csv(self, request):
        if request.method == "POST":
            csv_file = request.FILES["csv_file"]
            reader = csv.reader(codecs.iterdecode(csv_file, "utf-8"))
            list_id = request.POST.get("list")
            address_list = AddressList.objects.get(id=list_id)
            duplicate_count = 0
            success_count = 0
            for row in reader:
                address = row[0].strip()
                try:
                    AddressListMember.objects.create(address=address, list=address_list)
                    success_count += 1
                except Exception:
                    duplicate_count += 1
                    continue

            self.message_user(
                request,
                "Imported %d addresses, skipped %d duplicates"
                % (success_count, duplicate_count),
            )
            return redirect("..")
        form = AddressListCsvImportForm()
        payload = {"form": form}
        return render(request, "account/address_list_csv_import_form.html", payload)


@admin.register(CustomPlatform)
class CustomPlatformAdmin(admin.ModelAdmin):
    list_display = ["name", "display_name", "platform_type", "is_evm", "description"]
    search_fields = ["name", "display_name", "description"]
    list_filter = ["platform_type", "is_evm"]


@admin.register(CustomCredentialRuleset)
class CustomCredentialRulesetAdmin(admin.ModelAdmin):
    list_display = ["name", "provider_id", "credential_type"]
    search_fields = ["name", "provider_id", "credential_type"]

    def get_readonly_fields(self, request, obj=None):
        # This makes name read-only after creation, but editable during creation
        if obj:
            return ["credential_type", "definition", "provider_id", "name"]
        else:
            return ["provider_id", "name"]


@admin.register(FeaturedCampaign)
class FeaturedCampaignAdmin(ScorerModelAdmin):
    list_display = ["partner_name", "header_text", "is_active", "display_order"]
    list_editable = ["is_active", "display_order"]
    ordering = ["display_order"]
