#
# Copyright (c) 2025, Daily
#
# SPDX-License-Identifier: BSD 2-Clause License
#

"""
The account's organization state, its first organization, and whether billing
lets it start sessions.

These functions return what they find and print nothing, so every command that
reports on an account (`auth login`, `auth onboard`) shares one reading of the
API's answers.
"""

import asyncio
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger

from pipecatcloud._utils.log_utils import describe_api_error
from pipecatcloud.config import DEFAULT_DASHBOARD_HOST

if TYPE_CHECKING:
    from pipecatcloud.api import _API

# The API's rule for an organization ID: its namespace in every cloud region,
# so a DNS label. Checked here first so a bad ID fails before any request.
ORG_NAME_PATTERN = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
ORG_NAME_MIN_LENGTH = 3
ORG_NAME_MAX_LENGTH = 63
ORG_NAME_RULE = (
    f"An organization ID is {ORG_NAME_MIN_LENGTH} to {ORG_NAME_MAX_LENGTH} characters of "
    "lowercase letters, numbers and hyphens, and starts and ends with a letter or number."
)

TRIAL_CODE_MAX_LENGTH = 255

# How long to wait before asking once more when the redeem route does not find
# the organization (404) or the user in it (401). Right after onboarding creates
# an organization, the API can read from a replica that has not caught up yet.
TRIAL_CODE_RETRY_DELAY_SECONDS = 2.0

# Why a trial code was not applied. The first two are the API's own reasons.
TrialCodeReason = Literal[
    "already_redeemed",  # the organization has an active trial
    "already_used",  # the organization has used this code before
    "invalid",  # the API did not accept the code
    "joined_existing_organization",  # no organization was created to apply it to
    "has_organization",  # onboarding refused: the account already has one
    "outcome_unknown",  # not known whether this run created the organization
    "organization_unknown",  # the organization set up could not be identified
    "error",  # the request failed; the code may be fine
]


def validate_org_name(name: str) -> str | None:
    """The problem with an organization ID, or None when the API's rule allows it."""
    if not ORG_NAME_MIN_LENGTH <= len(name) <= ORG_NAME_MAX_LENGTH:
        return f"'{name}' is {len(name)} characters long. {ORG_NAME_RULE}"
    if not ORG_NAME_PATTERN.fullmatch(name):
        return f"'{name}' is not a valid organization ID. {ORG_NAME_RULE}"
    return None


def validate_trial_code(code: str) -> str | None:
    """The problem with a trial code's form, or None. Whether the code exists is
    for the API to say."""
    if not code:
        return "The trial code is empty."
    if len(code) > TRIAL_CODE_MAX_LENGTH:
        return f"A trial code is at most {TRIAL_CODE_MAX_LENGTH} characters long."
    return None


@dataclass(frozen=True)
class OrganizationRef:
    """An organization as the CLI names it: its ID and its display name."""

    name: str
    verbose_name: str | None = None

    @classmethod
    def from_api(cls, org: Any) -> "OrganizationRef | None":
        if not isinstance(org, dict) or not isinstance(org.get("name"), str) or not org["name"]:
            return None
        verbose_name = org.get("verboseName")
        return cls(org["name"], verbose_name if isinstance(verbose_name, str) else None)

    @classmethod
    def from_json(cls, org: Any) -> "OrganizationRef | None":
        """The reverse of `to_json`."""
        if not isinstance(org, dict):
            return None
        return cls.from_api({"name": org.get("name"), "verboseName": org.get("verbose_name")})

    def to_json(self) -> dict:
        return {"name": self.name, "verbose_name": self.verbose_name}


UNREADABLE_ORGANIZATION_LIST = "The API's list of your organizations could not be read"


class AccountLookupError(Exception):
    """The account's organizations could not be read.

    `unauthorized` is True when the API refused the token itself, so the user
    has to sign in again. `error` is the API's error body, or the client's
    record of a request that got no answer.
    """

    def __init__(self, error: Any, status: int | None, unauthorized: bool = False):
        super().__init__("could not read the account's organizations")
        self.error = error
        self.status = status
        self.unauthorized = unauthorized


async def list_account_organizations(api: "_API") -> list[OrganizationRef]:
    """The organizations the signed-in account belongs to.

    The organization list answers 401 for a valid sign-in that the API holds no
    user record for yet: an account created moments ago, before the sign-up
    reached the API. Such an account belongs to no organization, and onboarding
    creates its record. The user endpoint tells it from a refused token, since
    it answers for any valid one. Raises AccountLookupError otherwise.

    Only an explicit list counts as an answer, `{"organizations": []}` included.
    A body without one, or an entry without an ID, is a lookup that failed:
    read as "no organization", it would clear the active one or let onboarding
    create a second.
    """
    body, error = await api.bubble_error().account_organizations()
    if not error:
        orgs = body.get("organizations") if isinstance(body, dict) else None
        refs = [OrganizationRef.from_api(o) for o in orgs] if isinstance(orgs, list) else None
        if refs is None or any(ref is None for ref in refs):
            logger.debug("Organization list answer was not in the expected shape")
            raise AccountLookupError({"error": UNREADABLE_ORGANIZATION_LIST}, 200)
        return [ref for ref in refs if ref]

    status = api.error_status
    if status != 401:
        raise AccountLookupError(error, status)

    _, user_error = await api.bubble_error().whoami()
    if not user_error:
        logger.debug("Organization list refused a token the user endpoint accepts: new account")
        return []
    user_status = api.error_status
    raise AccountLookupError(user_error, user_status, unauthorized=user_status == 401)


@dataclass(frozen=True)
class BillingStatus:
    """Whether billing lets the organization start sessions."""

    payment_method_on_file: bool
    trial_active: bool
    billing_ready: bool
    billing_url: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> "BillingStatus | None":
        if not isinstance(data, dict):
            return None
        payment_method_on_file = data.get("paymentMethodOnFile")
        trial_active = data.get("trialActive")
        billing_ready = data.get("billingReady")
        if not (
            isinstance(payment_method_on_file, bool)
            and isinstance(trial_active, bool)
            and isinstance(billing_ready, bool)
        ):
            return None
        url = data.get("billingUrl")
        return cls(
            payment_method_on_file,
            trial_active,
            billing_ready,
            billing_url=url if isinstance(url, str) and url else None,
        )

    def to_json(self) -> dict:
        return {
            "payment_method_on_file": self.payment_method_on_file,
            "trial_active": self.trial_active,
            "billing_ready": self.billing_ready,
        }


async def fetch_billing_status(api: "_API", org: str) -> BillingStatus | None:
    """The organization's billing status, or None when it is unknown: an API
    without the route (404), any other failure, or an answer of another shape.
    Never raises for the API's answer; readiness is only ever reported."""
    data, error = await api.bubble_error().organization_billing_status(org)
    if error:
        status = api.error_status
        logger.debug(f"Billing status unavailable: status {status}, {describe_api_error(error)}")
        return None
    billing = BillingStatus.from_api(data)
    if billing is None:
        logger.debug("Billing status answer was not in the expected shape")
    return billing


def billing_link(org: str, status: BillingStatus | None, dashboard_host: str | None) -> str:
    """Where to add a card or redeem a trial code: the API's link when it gave
    one, otherwise the organization's billing page in the dashboard."""
    if status is not None and status.billing_url:
        return status.billing_url
    host = (dashboard_host or DEFAULT_DASHBOARD_HOST).rstrip("/")
    return f"{host}/{org}/settings/billing"


@dataclass(frozen=True)
class TrialCodeResult:
    applied: bool
    reason: TrialCodeReason | None = None
    # The API's own words, when it gave any.
    message: str | None = None

    def to_json(self) -> dict:
        return {"applied": self.applied, "reason": self.reason, "message": self.message}


def _error_message(error: Any) -> str | None:
    if isinstance(error, dict):
        message = error.get("error") or error.get("message")
        return message if isinstance(message, str) and message else None
    return None


async def redeem_trial_code(api: "_API", org: str, code: str) -> TrialCodeResult:
    """Redeem a trial code on the organization and say how it went.

    The route answers 400 for anything wrong with the code itself. A 404 (no
    such organization) or 401 (not a member) says nothing about the code: for an
    organization created moments ago it is most likely a read that has not
    caught up, so it is asked once more after a short wait, then reported as a
    failed request rather than a bad code.
    """
    data, error = await api.bubble_error().organization_redeem_trial_code(org, code)
    if error and api.error_status in (401, 404):
        await asyncio.sleep(TRIAL_CODE_RETRY_DELAY_SECONDS)
        data, error = await api.bubble_error().organization_redeem_trial_code(org, code)
    if not error:
        if isinstance(data, dict) and data.get("trialCodeApplied") is False:
            return TrialCodeResult(False, "invalid")
        return TrialCodeResult(True)

    status = api.error_status
    message = _error_message(error)
    logger.debug(f"Trial code not redeemed: status {status}, {describe_api_error(error)}")
    if status == 409:
        reason = error.get("reason") if isinstance(error, dict) else None
        if reason in ("already_redeemed", "already_used"):
            return TrialCodeResult(False, reason, message)
        return TrialCodeResult(False, "error", message)
    if status == 400:
        return TrialCodeResult(False, "invalid", message)
    return TrialCodeResult(False, "error", message)


def onboarding_answer_outcome(data: Any) -> Literal["created", "joined"] | None:
    """What an onboarding answer says happened, or None when it doesn't say.

    An answer's `outcome`, "created" or "joined", says it outright and is taken
    over anything its shape suggests. Any other `outcome` says neither: a value
    added after this client was written must not be read as a creation, which
    would redeem a trial code. An answer without one is read by its shape. A
    new organization's answer carries its Daily domain, Stripe customer and
    trial-code flag. An invited
    account is joined to the organizations it was invited to instead, and that
    answer is the user and one of those organizations (null when none of them
    exists any more). Anything else, such as an answer whose body could not be
    read, says neither.
    """
    if not isinstance(data, dict):
        return None
    outcome = data.get("outcome")
    if outcome is not None:
        return outcome if outcome in ("created", "joined") else None
    if any(key in data for key in ("dailyDomain", "stripeCustomerId", "trialCodeApplied")):
        return "created"
    if "user" in data and "organization" in data:
        return "joined"
    return None


@dataclass
class OnboardOutcome:
    """What `auth onboard` did, for the console and for `--output json`."""

    # "unknown" when the answer did not say whether an organization was
    # created or joined; `organization` is then what the account has since.
    outcome: Literal["created", "joined", "unknown"]
    organization: OrganizationRef
    joined_organizations: list[OrganizationRef] = field(default_factory=list)
    # For "unknown": the account's other organizations, for the console.
    other_organizations: list[OrganizationRef] = field(default_factory=list)
    trial_code: TrialCodeResult | None = None
    billing: BillingStatus | None = None
    billing_url: str = ""
    # An ID (--org-name) and a display name (--display-name) that were not
    # used because the account joined an organization it was invited to.
    unused_org_name: str | None = None
    unused_display_name: str | None = None
    # False when `organization` was not stored as the active one: the token
    # came from PIPECAT_TOKEN, not the sign-in in the credentials file, or the
    # file took another sign-in while the command ran.
    active_organization_set: bool = True
    # Why not, for the console: "environment_token" or "sign_in_changed".
    not_stored_reason: str | None = None
    # The organization PIPECAT_ORG names, when `organization` was stored as the
    # active one and PIPECAT_ORG is set to another: commands use PIPECAT_ORG's.
    # Null whenever nothing was stored (`active_organization_set` false, as with
    # PIPECAT_TOKEN), whatever PIPECAT_ORG holds.
    pipecat_org_override: str | None = None

    def to_json(self) -> dict:
        return {
            "outcome": self.outcome,
            "organization": self.organization.to_json(),
            "active_organization_set": self.active_organization_set,
            "pipecat_org_override": self.pipecat_org_override,
            "joined_organizations": [o.to_json() for o in self.joined_organizations],
            "other_organizations": [o.to_json() for o in self.other_organizations],
            "trial_code": self.trial_code.to_json() if self.trial_code else None,
            "billing": self.billing.to_json() if self.billing else None,
            "billing_url": self.billing_url,
        }
