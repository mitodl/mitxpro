"""Tests for authentication views"""

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import factory
import pytest
from django.contrib.auth import get_user, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.db import transaction
from django.conf import settings
from django.test import Client, override_settings
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from faker import Faker
from hypothesis import Verbosity
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st
from hypothesis.extra.django import TestCase as HTestCase
from hypothesis.stateful import (
    Bundle,
    HealthCheck,
    RuleBasedStateMachine,
    consumes,
    precondition,
    rule,
)
from rest_framework import status
from social_core.backends.email import EmailAuth

from authentication.serializers import PARTIAL_PIPELINE_TOKEN_KEY
from authentication.utils import SocialAuthState
from compliance.constants import (
    DECISION_COMPLETED,
    DECISION_DECLINED,
    RESULT_DENIED,
    RESULT_SUCCESS,
)
from compliance.models import ExportsInquiryLog
from compliance.test_utils import (
    get_cybersource_test_settings,
    make_cybersource_response,
)
from mitxpro.test_utils import MockResponse, any_instance_of
from social_django.models import Partial

from users.factories import UserFactory, UserSocialAuthFactory

pytestmark = [pytest.mark.django_db]

NEW_EMAIL = "test@example.com"
NEXT_URL = "/next/url"

User = get_user_model()

fake = Faker()


@pytest.fixture
def email_user(user):
    """Fixture for a user that has an 'email' type UserSocialAuth"""
    UserSocialAuthFactory.create(user=user, provider=EmailAuth.name, uid=user.email)
    return user


def assert_api_call(  # noqa: PLR0913
    client,
    url,
    payload,
    expected,
    expect_authenticated=False,  # noqa: FBT002
    expect_status=status.HTTP_200_OK,
    use_defaults=True,  # noqa: FBT002
):
    """Run the API call and perform basic assertions"""
    assert bool(get_user(client).is_authenticated) is False

    response = client.post(reverse(url), payload, content_type="application/json")
    actual = response.json()

    defaults = {
        "errors": [],
        "field_errors": {},
        "redirect_url": None,
        "extra_data": {},
        "state": None,
        "provider": EmailAuth.name,
        "flow": None,
        "partial_token": any_instance_of(str),
    }

    assert actual == ({**defaults, **expected} if use_defaults else expected)
    assert response.status_code == expect_status

    assert bool(get_user(client).is_authenticated) is expect_authenticated

    return actual


@pytest.fixture
def mock_email_send(mocker):
    """Mock the email send API"""
    return mocker.patch("mail.verification_api.send_verification_email")


@contextmanager
def noop():
    """A no-op context manager"""
    yield


@contextmanager
def export_check_response(status, info_codes=None):
    """Context manager for configuring export check responses"""
    mock_client = MagicMock()
    mock_client.validate_export_compliance.return_value = make_cybersource_response(
        status, info_codes
    )
    with (
        override_settings(**get_cybersource_test_settings()),
        patch("compliance.api.get_cybersource_client", return_value=mock_client),
    ):
        yield


class AuthStateMachine(RuleBasedStateMachine):
    """
    State machine for auth flows

    How to understand this code:

    This code exercises our social auth APIs, which is basically a graph of nodes and edges that the user traverses.
    You can understand the bundles defined below to be the nodes and the methods of this class to be the edges.

    If you add a new state to the auth flows, create a new bundle to represent that state and define
    methods to define transitions into and (optionally) out of that state.
    """

    ConfirmationSentAuthStates = Bundle("confirmation-sent")
    ConfirmationRedeemedAuthStates = Bundle("confirmation-redeemed")
    RegisterExtraDetailsAuthStates = Bundle("register-details-extra")

    LoginPasswordAuthStates = Bundle("login-password")
    LoginPasswordAbandonedAuthStates = Bundle("login-password-abandoned")

    recaptcha_patcher = patch(
        "authentication.views.requests.post",
        return_value=MockResponse(
            content='{"success": true}', status_code=status.HTTP_200_OK
        ),
    )
    email_send_patcher = patch(
        "mail.verification_api.send_verification_email", autospec=True
    )
    mock_edx_name_patcher = patch(
        "users.serializers.validate_name_with_edx",
        return_value="",
    )
    courseware_api_patcher = patch("authentication.pipeline.user.courseware_api")
    courseware_tasks_patcher = patch("authentication.pipeline.user.courseware_tasks")

    def __init__(self):
        """Setup the machine"""
        super().__init__()
        # wrap the execution in a django transaction, similar to django's TestCase
        self.atomic = transaction.atomic()
        self.atomic.__enter__()

        # wrap the execution in a patch()
        self.mock_email_send = self.email_send_patcher.start()
        self.mock_edx_name_api = self.mock_edx_name_patcher.start()
        self.mock_courseware_api = self.courseware_api_patcher.start()
        self.mock_courseware_tasks = self.courseware_tasks_patcher.start()

        # django test client
        self.client = Client()

        # shared data
        self.email = fake.email()
        self.user = None
        self.password = "password123"  # noqa: S105

        # track whether we've hit an action that starts a flow or not
        self.flow_started = False
        # the "next" url saved in this browser's session, if any
        self.next_url = None

    def teardown(self):
        """Cleanup from a run"""
        # clear the mailbox
        del mail.outbox[:]

        # stop the patches
        self.email_send_patcher.stop()
        self.courseware_api_patcher.stop()
        self.courseware_tasks_patcher.stop()
        self.mock_edx_name_patcher.stop()

        # end the transaction with a rollback to cleanup any state
        transaction.set_rollback(True)  # noqa: FBT003, RUF100
        self.atomic.__exit__(None, None, None)

    def confirm_link_nonce(self, link_payload):
        """Open a verification link: it always asks for confirmation; return the nonce"""
        result = self.client.post(
            reverse("psa-register-confirm"),
            link_payload,
            content_type="application/json",
        ).json()
        assert result["state"] == SocialAuthState.STATE_REGISTER_CONFIRM_REQUIRED
        return result["extra_data"]["confirmation_nonce"]

    def create_existing_user(self):
        """Create an existing user"""
        self.user = UserFactory.create(email=self.email)
        self.user.set_password(self.password)
        self.user.save()
        UserSocialAuthFactory.create(
            user=self.user, provider=EmailAuth.name, uid=self.user.email
        )

    @rule(
        target=ConfirmationSentAuthStates,
        recaptcha_enabled=st.sampled_from([True, False]),
    )
    @precondition(lambda self: not self.flow_started)
    def register_email_not_exists(self, recaptcha_enabled):
        """Register email not exists"""
        self.flow_started = True

        with ExitStack() as stack:
            mock_recaptcha_success = None
            if recaptcha_enabled:
                mock_recaptcha_success = stack.enter_context(self.recaptcha_patcher)
                stack.enter_context(override_settings(**{"RECAPTCHA_SITE_KEY": "fake"}))
            result = assert_api_call(
                self.client,
                "psa-register-email",
                {
                    "flow": SocialAuthState.FLOW_REGISTER,
                    "email": self.email,
                    **({"recaptcha": "fake"} if recaptcha_enabled else {}),
                },
                {
                    "flow": SocialAuthState.FLOW_REGISTER,
                    "partial_token": None,
                    "state": SocialAuthState.STATE_REGISTER_CONFIRM_SENT,
                },
            )
            self.mock_email_send.assert_called_once()
            if mock_recaptcha_success:
                mock_recaptcha_success.assert_called_once()
            return result

    @rule(
        target=LoginPasswordAuthStates, recaptcha_enabled=st.sampled_from([True, False])
    )
    @precondition(lambda self: not self.flow_started)
    def register_email_exists(self, recaptcha_enabled):
        """Register email exists"""
        self.flow_started = True
        self.create_existing_user()

        with ExitStack() as stack:
            mock_recaptcha_success = None
            if recaptcha_enabled:
                mock_recaptcha_success = stack.enter_context(self.recaptcha_patcher)
                stack.enter_context(override_settings(**{"RECAPTCHA_SITE_KEY": "fake"}))

            self.next_url = NEXT_URL
            result = assert_api_call(
                self.client,
                "psa-register-email",
                {
                    "flow": SocialAuthState.FLOW_REGISTER,
                    "email": self.email,
                    "next": NEXT_URL,
                    **({"recaptcha": "fake"} if recaptcha_enabled else {}),
                },
                {
                    "flow": SocialAuthState.FLOW_REGISTER,
                    "state": SocialAuthState.STATE_LOGIN_PASSWORD,
                    "errors": ["Password is required to login"],
                },
            )
            self.mock_email_send.assert_not_called()
            if mock_recaptcha_success:
                mock_recaptcha_success.assert_called_once()
            return result

    @rule()
    @precondition(lambda self: not self.flow_started)
    def register_email_not_exists_with_recaptcha_invalid(self):
        """Yield a function for this step"""
        self.flow_started = True
        with (
            patch(
                "authentication.views.requests.post",
                return_value=MockResponse(
                    content='{"success": false, "error-codes": ["bad-request"]}',
                    status_code=status.HTTP_200_OK,
                ),
            ) as mock_recaptcha_failure,
            override_settings(**{"RECAPTCHA_SITE_KEY": "fakse"}),
        ):
            assert_api_call(
                self.client,
                "psa-register-email",
                {
                    "flow": SocialAuthState.FLOW_REGISTER,
                    "email": NEW_EMAIL,
                    "recaptcha": "fake",
                },
                {"error-codes": ["bad-request"], "success": False},
                expect_status=status.HTTP_400_BAD_REQUEST,
                use_defaults=False,
            )
            mock_recaptcha_failure.assert_called_once()
            self.mock_email_send.assert_not_called()

    @rule()
    @precondition(lambda self: not self.flow_started)
    def login_email_not_exists(self):
        """Login for an email that doesn't exist"""
        self.flow_started = True
        assert_api_call(
            self.client,
            "psa-login-email",
            {"flow": SocialAuthState.FLOW_LOGIN, "email": self.email},
            {
                "field_errors": {"email": "Couldn't find your account"},
                "flow": SocialAuthState.FLOW_LOGIN,
                "partial_token": None,
                "state": SocialAuthState.STATE_REGISTER_REQUIRED,
            },
        )
        assert User.objects.filter(email=self.email).exists() is False

    @rule(target=LoginPasswordAuthStates)
    @precondition(lambda self: not self.flow_started)
    def login_email_exists(self):
        """Login with a user that exists"""
        self.flow_started = True
        self.create_existing_user()

        self.next_url = NEXT_URL
        return assert_api_call(
            self.client,
            "psa-login-email",
            {
                "flow": SocialAuthState.FLOW_LOGIN,
                "email": self.user.email,
                "next": NEXT_URL,
            },
            {
                "flow": SocialAuthState.FLOW_LOGIN,
                "state": SocialAuthState.STATE_LOGIN_PASSWORD,
                "extra_data": {"name": self.user.name},
            },
        )

    @rule(
        target=LoginPasswordAbandonedAuthStates,
        auth_state=consumes(RegisterExtraDetailsAuthStates),
    )
    @precondition(lambda self: self.flow_started)
    def login_email_abandoned(self, auth_state):
        """Login with a user that abandoned the register flow"""
        # NOTE: This works by "consuming" an extra details auth state,
        #       but discarding the state and starting a new login.
        #       It then re-targets the new state into the extra details again.
        auth_state = (  # noqa: F841
            None  # assign None to ensure no accidental usage here
        )

        self.next_url = NEXT_URL
        return assert_api_call(
            self.client,
            "psa-login-email",
            {
                "flow": SocialAuthState.FLOW_LOGIN,
                "email": self.user.email,
                "next": NEXT_URL,
            },
            {
                "flow": SocialAuthState.FLOW_LOGIN,
                "state": SocialAuthState.STATE_LOGIN_PASSWORD,
                "extra_data": {"name": self.user.name},
            },
        )

    @rule(
        target=RegisterExtraDetailsAuthStates,
        auth_state=consumes(LoginPasswordAbandonedAuthStates),
    )
    def login_password_abandoned(self, auth_state):
        """Login with an abandoned registration user"""
        return assert_api_call(
            self.client,
            "psa-login-password",
            {
                "flow": auth_state["flow"],
                "partial_token": auth_state["partial_token"],
                "password": self.password,
            },
            {
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_REGISTER_EXTRA_DETAILS,
            },
        )

    @rule(auth_state=consumes(LoginPasswordAuthStates))
    def login_password_valid(self, auth_state):
        """Login with a valid password"""
        assert_api_call(
            self.client,
            "psa-login-password",
            {
                "flow": auth_state["flow"],
                "partial_token": auth_state["partial_token"],
                "password": self.password,
            },
            {
                "flow": auth_state["flow"],
                "redirect_url": NEXT_URL,
                "partial_token": None,
                "state": SocialAuthState.STATE_SUCCESS,
            },
            expect_authenticated=True,
        )

    @rule(target=LoginPasswordAuthStates, auth_state=consumes(LoginPasswordAuthStates))
    def login_password_invalid(self, auth_state):
        """Login with an invalid password"""
        return assert_api_call(
            self.client,
            "psa-login-password",
            {
                "flow": auth_state["flow"],
                "partial_token": auth_state["partial_token"],
                "password": "invalidpass",
            },
            {
                "field_errors": {
                    "password": "Unable to login with that email and password combination"
                },
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_ERROR,
            },
        )

    @rule(
        auth_state=consumes(LoginPasswordAuthStates),
        verify_exports=st.sampled_from([True, False]),
    )
    def login_password_user_inactive(self, auth_state, verify_exports):
        """Login for an inactive user"""
        self.user.is_active = False
        self.user.save()

        cm = export_check_response(DECISION_COMPLETED) if verify_exports else noop()

        with cm:
            assert_api_call(
                self.client,
                "psa-login-password",
                {
                    "flow": auth_state["flow"],
                    "partial_token": auth_state["partial_token"],
                    "password": self.password,
                },
                {
                    "flow": auth_state["flow"],
                    "redirect_url": NEXT_URL,
                    "partial_token": None,
                    "state": SocialAuthState.STATE_SUCCESS,
                },
                expect_authenticated=True,
            )

    @rule(auth_state=consumes(LoginPasswordAuthStates))
    def login_password_exports_temporary_error(self, auth_state):
        """Login for a user who hasn't been OFAC verified yet"""
        with (
            override_settings(**get_cybersource_test_settings()),
            patch(
                "authentication.pipeline.compliance.api.verify_user_with_exports",
                side_effect=Exception("register_details_export_temporary_error"),
            ),
        ):
            assert_api_call(
                self.client,
                "psa-login-password",
                {
                    "flow": auth_state["flow"],
                    "partial_token": auth_state["partial_token"],
                    "password": self.password,
                },
                {
                    "flow": auth_state["flow"],
                    "partial_token": None,
                    "state": SocialAuthState.STATE_ERROR_TEMPORARY,
                    "errors": [
                        "Unable to register at this time, please try again later"
                    ],
                },
            )

    @rule(
        target=ConfirmationRedeemedAuthStates,
        auth_state=consumes(ConfirmationSentAuthStates),
    )
    def redeem_confirmation_code(self, auth_state):
        """Redeem a registration confirmation code"""
        _, _, code, partial_token = self.mock_email_send.call_args[0]
        link_payload = {
            "flow": auth_state["flow"],
            "verification_code": code.code,
            "partial_token": partial_token,
        }
        # opening the link always asks the user to confirm the email first
        prompt = assert_api_call(
            self.client,
            "psa-register-confirm",
            link_payload,
            {
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_REGISTER_CONFIRM_REQUIRED,
                "partial_token": None,
                "extra_data": {
                    "email": self.email,
                    "confirmation_nonce": any_instance_of(str),
                },
            },
        )
        return assert_api_call(
            self.client,
            "psa-register-confirm",
            {
                **link_payload,
                "partial_pipeline_confirm": "1",
                "partial_pipeline_confirm_nonce": prompt["extra_data"][
                    "confirmation_nonce"
                ],
            },
            {
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_REGISTER_DETAILS,
            },
        )

    @rule(auth_state=consumes(ConfirmationRedeemedAuthStates))
    def redeem_confirmation_code_twice(self, auth_state):
        """Redeeming a code twice should fail"""
        _, _, code, partial_token = self.mock_email_send.call_args[0]
        link_payload = {
            "flow": auth_state["flow"],
            "verification_code": code.code,
            "partial_token": partial_token,
        }
        assert_api_call(
            self.client,
            "psa-register-confirm",
            {
                **link_payload,
                "partial_pipeline_confirm": "1",
                "partial_pipeline_confirm_nonce": self.confirm_link_nonce(link_payload),
            },
            {
                "errors": [],
                "flow": auth_state["flow"],
                "redirect_url": None,
                "partial_token": None,
                "state": SocialAuthState.STATE_INVALID_LINK,
            },
        )

    @rule(auth_state=consumes(ConfirmationRedeemedAuthStates))
    def redeem_confirmation_code_twice_existing_user(self, auth_state):
        """
        Redeeming a code twice with an existing user reports the existing account right away,
        without asking to continue first
        """
        _, _, code, partial_token = self.mock_email_send.call_args[0]
        self.create_existing_user()
        assert_api_call(
            self.client,
            "psa-register-confirm",
            {
                "flow": auth_state["flow"],
                "verification_code": code.code,
                "partial_token": partial_token,
            },
            {
                "errors": [],
                "flow": auth_state["flow"],
                "redirect_url": None,
                "partial_token": None,
                "state": SocialAuthState.STATE_EXISTING_ACCOUNT,
            },
        )

    @rule(
        target=RegisterExtraDetailsAuthStates,
        auth_state=consumes(ConfirmationRedeemedAuthStates),
    )
    def register_details(self, auth_state):
        """Complete the register confirmation details page"""
        result = assert_api_call(
            self.client,
            "psa-register-details",
            {
                "flow": auth_state["flow"],
                "partial_token": auth_state["partial_token"],
                "password": self.password,
                "name": "Sally Smith",
                "legal_address": {
                    "first_name": "Sally",
                    "last_name": "Smith",
                    "street_address": ["Main Street"],
                    "country": "US",
                    "state_or_territory": "US-CO",
                    "city": "Boulder",
                    "postal_code": "02183",
                },
            },
            {
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_REGISTER_EXTRA_DETAILS,
            },
        )
        self.user = User.objects.get(email=self.email)
        return result

    @rule(
        target=RegisterExtraDetailsAuthStates,
        auth_state=consumes(ConfirmationRedeemedAuthStates),
    )
    def register_details_export_success(self, auth_state):
        """Complete the register confirmation details page with exports enabled"""
        with export_check_response(DECISION_COMPLETED):
            result = assert_api_call(
                self.client,
                "psa-register-details",
                {
                    "flow": auth_state["flow"],
                    "partial_token": auth_state["partial_token"],
                    "password": self.password,
                    "name": "Sally Smith",
                    "legal_address": {
                        "first_name": "Sally",
                        "last_name": "Smith",
                        "street_address": ["Main Street"],
                        "country": "US",
                        "state_or_territory": "US-CO",
                        "city": "Boulder",
                        "postal_code": "02183",
                    },
                },
                {
                    "flow": auth_state["flow"],
                    "state": SocialAuthState.STATE_REGISTER_EXTRA_DETAILS,
                },
            )
            assert ExportsInquiryLog.objects.filter(user__email=self.email).exists()
            assert (
                ExportsInquiryLog.objects.get(user__email=self.email).computed_result
                == RESULT_SUCCESS
            )
            assert len(mail.outbox) == 0

            self.user = User.objects.get(email=self.email)
            return result

    @rule(auth_state=consumes(ConfirmationRedeemedAuthStates))
    def register_details_export_reject(self, auth_state):
        """Complete the register confirmation details page with exports enabled"""
        with export_check_response(DECISION_DECLINED):
            assert_api_call(
                self.client,
                "psa-register-details",
                {
                    "flow": auth_state["flow"],
                    "partial_token": auth_state["partial_token"],
                    "password": self.password,
                    "name": "Sally Smith",
                    "legal_address": {
                        "first_name": "Sally",
                        "last_name": "Smith",
                        "street_address": ["Main Street"],
                        "country": "US",
                        "state_or_territory": "US-CO",
                        "city": "Boulder",
                        "postal_code": "02183",
                    },
                },
                {
                    "flow": auth_state["flow"],
                    "partial_token": None,
                    "errors": ["Error code: CS_DECLINED"],
                    "state": SocialAuthState.STATE_USER_BLOCKED,
                },
            )
            assert ExportsInquiryLog.objects.filter(user__email=self.email).exists()
            assert (
                ExportsInquiryLog.objects.get(user__email=self.email).computed_result
                == RESULT_DENIED
            )
            assert len(mail.outbox) == 1

    @rule(auth_state=consumes(ConfirmationRedeemedAuthStates))
    def register_details_export_temporary_error(self, auth_state):
        """Complete the register confirmation details page with exports raising a temporary error"""
        with (
            override_settings(**get_cybersource_test_settings()),
            patch(
                "authentication.pipeline.compliance.api.verify_user_with_exports",
                side_effect=Exception("register_details_export_temporary_error"),
            ),
        ):
            assert_api_call(
                self.client,
                "psa-register-details",
                {
                    "flow": auth_state["flow"],
                    "partial_token": auth_state["partial_token"],
                    "password": self.password,
                    "name": "Sally Smith",
                    "legal_address": {
                        "first_name": "Sally",
                        "last_name": "Smith",
                        "street_address": ["Main Street"],
                        "country": "US",
                        "state_or_territory": "US-CO",
                        "city": "Boulder",
                        "postal_code": "02183",
                    },
                },
                {
                    "flow": auth_state["flow"],
                    "partial_token": None,
                    "errors": [
                        "Unable to register at this time, please try again later"
                    ],
                    "state": SocialAuthState.STATE_ERROR_TEMPORARY,
                },
            )
            assert not ExportsInquiryLog.objects.filter(user__email=self.email).exists()
            assert len(mail.outbox) == 0

    @rule(auth_state=consumes(RegisterExtraDetailsAuthStates))
    def register_user_extra_details(self, auth_state):
        """Complete the user's extra details"""
        assert_api_call(
            self.client,
            "psa-register-extra",
            {
                "flow": auth_state["flow"],
                "partial_token": auth_state["partial_token"],
                "gender": "f",
                "birth_year": "2000",
                "company": "MIT",
                "job_title": "QA Manager",
            },
            {
                "flow": auth_state["flow"],
                "state": SocialAuthState.STATE_SUCCESS,
                "partial_token": None,
                "redirect_url": self.next_url,
            },
            expect_authenticated=True,
        )


AuthStateMachine.TestCase.settings = hypothesis_settings(
    max_examples=100,
    stateful_step_count=10,
    deadline=None,
    verbosity=Verbosity.normal,
    suppress_health_check=[HealthCheck.filter_too_much],
)


class AuthStateTestCase(HTestCase, AuthStateMachine.TestCase):
    """TestCase for AuthStateMachine"""


@pytest.mark.usefixtures("mock_email_send")
def test_new_register_no_session_partial(client):
    """
    When a user registers for the first time and a verification email is sent, the partial
    token should be cleared from the session. The Partial object associated with that token should
    only be used when it's matched from the email verification link.
    """
    assert_api_call(
        client,
        "psa-register-email",
        {"flow": SocialAuthState.FLOW_REGISTER, "email": NEW_EMAIL},
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "partial_token": None,
            "state": SocialAuthState.STATE_REGISTER_CONFIRM_SENT,
        },
    )
    assert PARTIAL_PIPELINE_TOKEN_KEY not in client.session.keys()  # noqa: SIM118


def _start_registration(client, mock_email_send, email=NEW_EMAIL):
    """Register an email in the given browser and return the emailed (code, partial_token)"""
    client.post(
        reverse("psa-register-email"),
        {"flow": SocialAuthState.FLOW_REGISTER, "email": email},
        content_type="application/json",
    )
    _, _, code, partial_token = mock_email_send.call_args[0]
    return code.code, partial_token


def _post(client, url, payload):
    """POST json to an auth API and return the response json"""
    return client.post(reverse(url), payload, content_type="application/json").json()


@pytest.mark.django_db
def test_register_confirm_in_other_browser_requires_confirmation(mock_email_send):
    """
    A verification link opened in a browser that didn't start the registration must be
    explicitly confirmed before the registration resumes (CVE-2026-57179)
    """
    code, partial_token = _start_registration(Client(), mock_email_send)
    other_browser = Client()
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }

    result = _post(other_browser, "psa-register-confirm", link_payload)
    assert result["state"] == SocialAuthState.STATE_REGISTER_CONFIRM_REQUIRED
    assert result["extra_data"]["email"] == NEW_EMAIL
    nonce = result["extra_data"]["confirmation_nonce"]
    assert nonce

    result = _post(
        other_browser,
        "psa-register-confirm",
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": nonce,
        },
    )
    assert result["state"] == SocialAuthState.STATE_REGISTER_DETAILS
    assert result["partial_token"]


@pytest.mark.django_db
def test_register_confirm_in_same_browser_requires_confirmation(mock_email_send):
    """
    The browser that registered also has to confirm: the auth API has no CSRF protection, so
    another site could have started the registration in it
    """
    client = Client()
    code, partial_token = _start_registration(client, mock_email_send)

    result = _post(
        client,
        "psa-register-confirm",
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "verification_code": code,
            "partial_token": partial_token,
        },
    )

    assert result["state"] == SocialAuthState.STATE_REGISTER_CONFIRM_REQUIRED
    assert result["extra_data"]["email"] == NEW_EMAIL


@pytest.mark.django_db
def test_register_confirm_continue_form_encoded(mock_email_send):
    """A form-encoded Continue resumes registration (request values must not become lists)"""
    code, partial_token = _start_registration(Client(), mock_email_send)
    browser = Client()
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }
    nonce = _post(browser, "psa-register-confirm", link_payload)["extra_data"][
        "confirmation_nonce"
    ]

    result = browser.post(
        reverse("psa-register-confirm"),
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": nonce,
        },
    ).json()

    assert result["state"] == SocialAuthState.STATE_REGISTER_DETAILS


@pytest.mark.django_db
def test_register_confirm_in_other_browser_wrong_nonce(mock_email_send):
    """An external resume confirmation with the wrong nonce does not resume the registration"""
    code, partial_token = _start_registration(Client(), mock_email_send)
    other_browser = Client()
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }
    _post(other_browser, "psa-register-confirm", link_payload)

    result = _post(
        other_browser,
        "psa-register-confirm",
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": "not-the-nonce",
        },
    )
    # a confirmation that can't be resumed is reported as an expired link
    assert result["state"] == SocialAuthState.STATE_INVALID_LINK
    assert result["partial_token"] is None


@pytest.mark.django_db
def test_register_confirm_abandoned_by_new_registration(mock_email_send):
    """Starting a new registration ("not my email") abandons the pending link confirmation"""
    code, partial_token = _start_registration(Client(), mock_email_send)
    other_browser = Client()
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }
    nonce = _post(other_browser, "psa-register-confirm", link_payload)["extra_data"][
        "confirmation_nonce"
    ]

    _start_registration(other_browser, mock_email_send, email="mine@example.com")

    result = _post(
        other_browser,
        "psa-register-confirm",
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": nonce,
        },
    )
    assert result["state"] != SocialAuthState.STATE_REGISTER_DETAILS
    assert result["partial_token"] is None


@pytest.mark.django_db
def test_partials_do_not_store_password():
    """The password submitted to a partial pipeline step is never persisted in a stored Partial"""
    password = "a-very-secret-passw0rd"  # noqa: S105
    user = UserFactory.create(email=NEW_EMAIL)
    user.set_password("the-real-passw0rd")
    user.save()
    UserSocialAuthFactory.create(user=user, provider=EmailAuth.name, uid=user.email)
    client = Client()
    partial_token = _post(
        client,
        "psa-login-email",
        {"flow": SocialAuthState.FLOW_LOGIN, "email": NEW_EMAIL},
    )["partial_token"]

    result = _post(
        client,
        "psa-login-password",
        {
            "flow": SocialAuthState.FLOW_LOGIN,
            "partial_token": partial_token,
            "password": password,
        },
    )

    assert result["state"] == SocialAuthState.STATE_ERROR
    assert Partial.objects.exists()
    for partial in Partial.objects.all():
        assert password not in json.dumps(partial.data)


@pytest.mark.django_db
def test_partial_token_not_resumable_from_other_browser():
    """A partial token from another browser's login flow can't be used to resume it"""
    user = UserFactory.create(email=NEW_EMAIL)
    user.set_password("password123")
    user.save()
    UserSocialAuthFactory.create(user=user, provider=EmailAuth.name, uid=user.email)
    partial_token = _post(
        Client(),
        "psa-login-email",
        {"flow": SocialAuthState.FLOW_LOGIN, "email": NEW_EMAIL},
    )["partial_token"]

    other_browser = Client()
    result = _post(
        other_browser,
        "psa-login-password",
        {
            "flow": SocialAuthState.FLOW_LOGIN,
            "partial_token": partial_token,
            "password": "password123",
        },
    )
    # the user is sent back to the start of sign-in, not to the error page
    assert result["state"] == SocialAuthState.STATE_SESSION_EXPIRED
    assert result["flow"] == SocialAuthState.FLOW_LOGIN
    assert bool(get_user(other_browser).is_authenticated) is False


def test_login_email_error(client, mocker):
    """Tests email login with error result"""
    assert bool(get_user(client).is_authenticated) is False

    mocked_authenticate = mocker.patch(
        "authentication.serializers.SocialAuthSerializer._authenticate"
    )
    mocked_authenticate.return_value = "invalid"

    # start login with email
    response = client.post(
        reverse("psa-login-email"),
        {"flow": SocialAuthState.FLOW_LOGIN, "email": "anything@example.com"},
    )
    assert response.json() == {
        "errors": [],
        "field_errors": {},
        "flow": SocialAuthState.FLOW_LOGIN,
        "provider": EmailAuth.name,
        "redirect_url": None,
        "partial_token": None,
        "state": SocialAuthState.STATE_ERROR,
        "extra_data": {},
    }
    assert response.status_code == status.HTTP_200_OK

    assert bool(get_user(client).is_authenticated) is False


def test_login_email_hijacked(client, user, admin_user):
    """Test that a 403 response is returned for email login view if user is hijacked"""
    client.force_login(admin_user)
    client.post("/hijack/acquire/", {"user_pk": user.id})
    response = client.post(
        reverse("psa-login-email"),
        {"flow": SocialAuthState.FLOW_LOGIN, "email": "anything@example.com"},
    )
    assert response.status_code == 403


def test_register_email_hijacked(client, user, admin_user):
    """Test that a 403 response is returned for email register view if user is hijacked"""
    client.force_login(admin_user)
    client.post("/hijack/acquire/", {"user_pk": user.id})
    response = client.post(
        reverse("psa-register-email"),
        {"flow": SocialAuthState.FLOW_LOGIN, "email": "anything@example.com"},
    )
    assert response.status_code == 403


def test_get_social_auth_types(client, user):
    """Verify that get_social_auth_types returns a list of providers that the user has authenticated with"""
    social_auth_providers = ["provider1", "provider2"]
    url = reverse("get-auth-types-api")
    UserSocialAuthFactory.create_batch(
        2, user=user, provider=factory.Iterator(social_auth_providers)
    )
    client.force_login(user)
    resp = client.get(url)
    assert resp.json() == [{"provider": provider} for provider in social_auth_providers]


def test_well_known_openid_configuration(client):
    """Test that .well-known/openid-configuration returns the right data"""
    resp = client.get("/.well-known/openid-configuration")
    assert resp.json() == {
        "issuer": "http://localhost:8053",
        "authorization_endpoint": "http://localhost:8053/oauth2/authorize/",
        "token_endpoint": "http://localhost:8053/oauth2/token/",
    }


@pytest.mark.parametrize("body", ["123", '"abc"', "[1]", "null"])
@pytest.mark.parametrize(
    "url", ["psa-login-email", "psa-register-email", "psa-register-confirm"]
)
def test_auth_api_rejects_non_object_json(client, url, body):
    """A JSON body that isn't an object is rejected with 400, not a server error"""
    response = client.post(reverse(url), body, content_type="application/json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
@pytest.mark.parametrize("same_browser", [True, False])
@pytest.mark.parametrize(
    ("email_registered", "expected_state"),
    [
        (False, SocialAuthState.STATE_INVALID_LINK),
        (True, SocialAuthState.STATE_EXISTING_ACCOUNT),
    ],
)
def test_register_confirm_pre_upgrade_link_is_expired(
    mock_email_send, same_browser, email_registered, expected_state
):
    """
    A verification link whose partial predates social-auth-core 6 (no external-resume flag)
    can't be resumed; it is reported as an expired link so the user registers again, or as
    an existing account if that email has registered since
    """
    browser = Client()
    code, partial_token = _start_registration(browser, mock_email_send)
    partial = Partial.objects.get(token=partial_token)
    partial.data.pop("allow_external_resume")
    partial.save()
    if email_registered:
        UserFactory.create(email=NEW_EMAIL)

    result = _post(
        browser if same_browser else Client(),
        "psa-register-confirm",
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "verification_code": code,
            "partial_token": partial_token,
        },
    )

    assert result["state"] == expected_state
    assert result["partial_token"] is None


def _create_email_user(password="password123"):
    """Create a user who signs in with email and password"""
    user = UserFactory.create(email=NEW_EMAIL)
    user.set_password(password)
    user.save()
    UserSocialAuthFactory.create(user=user, provider=EmailAuth.name, uid=user.email)
    return user


@pytest.mark.django_db
def test_login_password_after_sign_in_restarted_in_another_tab():
    """
    Starting sign-in again in another tab replaces the session's partial, so submitting the
    first tab's password restarts the flow instead of showing the registration error page
    """
    _create_email_user()
    browser = Client()
    login_email = {"flow": SocialAuthState.FLOW_LOGIN, "email": NEW_EMAIL}
    first_tab_token = _post(browser, "psa-login-email", login_email)["partial_token"]
    second_tab_token = _post(browser, "psa-login-email", login_email)["partial_token"]
    assert first_tab_token != second_tab_token

    result = _post(
        browser,
        "psa-login-password",
        {
            "flow": SocialAuthState.FLOW_LOGIN,
            "partial_token": first_tab_token,
            "password": "password123",
        },
    )

    assert result["state"] == SocialAuthState.STATE_SESSION_EXPIRED
    assert result["errors"] == []
    assert bool(get_user(browser).is_authenticated) is False


@pytest.mark.django_db
def test_register_details_from_pre_upgrade_session_restarts(mock_email_send):
    """
    A registration in progress when social-auth-core 6 is deployed has no partial bound to
    the session (older versions never stored one), so the next step restarts the flow
    """
    browser = Client()
    code, partial_token = _start_registration(browser, mock_email_send)
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }
    nonce = _post(browser, "psa-register-confirm", link_payload)["extra_data"][
        "confirmation_nonce"
    ]
    details_token = _post(
        browser,
        "psa-register-confirm",
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": nonce,
        },
    )["partial_token"]
    # what a pre-upgrade session looks like: no partial token bound to it (sessions are
    # signed cookies, so the saved session has to be written back to the cookie)
    session = browser.session
    session.pop(PARTIAL_PIPELINE_TOKEN_KEY)
    session.save()
    browser.cookies[settings.SESSION_COOKIE_NAME] = session.session_key

    result = _post(
        browser,
        "psa-register-details",
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "partial_token": details_token,
            "name": "Sally Smith",
            "password": "password123",
        },
    )

    assert result["state"] == SocialAuthState.STATE_SESSION_EXPIRED
    assert result["flow"] == SocialAuthState.FLOW_REGISTER


@pytest.mark.django_db
def test_register_confirm_link_opened_in_two_tabs(mock_email_send):
    """Opening the verification link in a second tab keeps the first tab's Continue working"""
    code, partial_token = _start_registration(Client(), mock_email_send)
    browser = Client()
    link_payload = {
        "flow": SocialAuthState.FLOW_REGISTER,
        "verification_code": code,
        "partial_token": partial_token,
    }
    first_tab = _post(browser, "psa-register-confirm", link_payload)
    second_tab = _post(browser, "psa-register-confirm", link_payload)
    nonce = first_tab["extra_data"]["confirmation_nonce"]
    assert second_tab["extra_data"]["confirmation_nonce"] == nonce

    result = _post(
        browser,
        "psa-register-confirm",
        {
            **link_payload,
            "partial_pipeline_confirm": "1",
            "partial_pipeline_confirm_nonce": nonce,
        },
    )

    assert result["state"] == SocialAuthState.STATE_REGISTER_DETAILS


@pytest.mark.django_db
def test_register_confirm_link_for_existing_account(mock_email_send):
    """A link for an email that already has an account says so instead of asking to continue"""
    code, partial_token = _start_registration(Client(), mock_email_send)
    UserFactory.create(email=NEW_EMAIL)

    result = _post(
        Client(),
        "psa-register-confirm",
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "verification_code": code,
            "partial_token": partial_token,
        },
    )

    assert result["state"] == SocialAuthState.STATE_EXISTING_ACCOUNT
    assert result["extra_data"] == {}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "confirmation",
    [
        {"partial_pipeline_confirm": "1"},
        {"partial_pipeline_confirm": "1", "partial_pipeline_confirm_nonce": ""},
        {"partial_pipeline_confirm": "1", "partial_pipeline_confirm_nonce": "guess"},
    ],
    ids=["no-nonce", "empty-nonce", "guessed-nonce"],
)
def test_register_confirm_crafted_link_requires_confirmation(
    mock_email_send, confirmation
):
    """
    A link that already carries partial_pipeline_confirm (with no nonce, or a guessed one),
    opened in a browser with nothing pending, still asks the user to confirm: this is the
    cross-site request the CVE fix guards against
    """
    code, partial_token = _start_registration(Client(), mock_email_send)
    next_step = Partial.objects.get(token=partial_token).next_step
    fresh_browser = Client()

    result = _post(
        fresh_browser,
        "psa-register-confirm",
        {
            "flow": SocialAuthState.FLOW_REGISTER,
            "verification_code": code,
            "partial_token": partial_token,
            **confirmation,
        },
    )

    assert result["state"] == SocialAuthState.STATE_REGISTER_CONFIRM_REQUIRED
    assert result["partial_token"] is None
    assert result["extra_data"]["confirmation_nonce"] != confirmation.get(
        "partial_pipeline_confirm_nonce"
    )
    # the registration did not move past email verification
    assert Partial.objects.get(token=partial_token).next_step == next_step
    assert User.objects.filter(email=NEW_EMAIL).exists() is False


@pytest.mark.parametrize(
    ("new_password", "expected_status"),
    [
        ("short12", status.HTTP_400_BAD_REQUEST),
        ("longer12", status.HTTP_204_NO_CONTENT),
    ],
)
def test_password_reset_confirm_minimum_length(new_password, expected_status):
    """Resetting to a password too short to sign in with is rejected"""
    user = _create_email_user()

    response = Client().post(
        reverse("password-reset-confirm-api"),
        {
            "uid": urlsafe_base64_encode(force_bytes(user.pk)),
            "token": default_token_generator.make_token(user),
            "new_password": new_password,
            "re_new_password": new_password,
        },
        content_type="application/json",
    )

    assert response.status_code == expected_status
    user.refresh_from_db()
    assert user.check_password(new_password) is (
        expected_status == status.HTTP_204_NO_CONTENT
    )


@pytest.mark.parametrize(
    ("new_password", "expected_status"),
    [
        ("short12", status.HTTP_400_BAD_REQUEST),
        ("longer12", status.HTTP_204_NO_CONTENT),
    ],
)
def test_set_password_minimum_length(new_password, expected_status):
    """Changing to a password too short to sign in with is rejected"""
    user = _create_email_user()
    client = Client()
    client.force_login(user)

    response = client.post(
        reverse("set-password-api"),
        {"current_password": "password123", "new_password": new_password},
        content_type="application/json",
    )

    assert response.status_code == expected_status
    user.refresh_from_db()
    assert user.check_password(new_password) is (
        expected_status == status.HTTP_204_NO_CONTENT
    )
