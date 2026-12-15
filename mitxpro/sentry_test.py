"""Tests for Sentry event scrubbing."""

import json
import logging

import pytest
import sentry_sdk
import stripe
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from django.test import Client

from b2b_ecommerce.constants import (
    REFERENCE_NUMBER_PREFIX as B2B_REFERENCE_NUMBER_PREFIX,
)
from ecommerce.api import generate_cybersource_sa_signature
from ecommerce.constants import (
    REFERENCE_NUMBER_PREFIX as B2C_REFERENCE_NUMBER_PREFIX,
)
from ecommerce.constants import (
    STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED,
    STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED,
)
from mitxpro.sentry import (
    before_send,
    scrub_pg_detail,
    scrub_pg_details,
    scrub_request_body,
)

# A real MITXONLINE-6PK exception value, with the learner identifiers replaced.
PG_INTEGRITY_ERROR = (
    'null value in column "name" of relation "users_user" violates not-null '
    "constraint\n"
    "DETAIL:  Failing row contains (1863408, , 2026-08-07 18:38:14.503726+00, f, "
    "learner@example.invalid, learner@example.invalid, null, f, t, "
    "12d7dfc5-6f84-46db-9383-2d7079434173, 1863408, learner@example.invalid, f)."
)
PG_PRIMARY_MESSAGE = (
    'null value in column "name" of relation "users_user" violates not-null constraint'
)


class FakeTransport(Transport):
    """Collect outgoing events instead of sending them."""

    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        self.events.extend(
            item.payload.json for item in envelope.items if item.type == "event"
        )


@pytest.fixture
def sentry_transport():
    """Initialize the real SDK with before_send, and detach it afterwards."""
    transport = FakeTransport()
    sentry_sdk.init(
        dsn="https://k@o0.ingest.sentry.io/0",
        transport=transport,
        before_send=before_send,
        default_integrations=False,
        integrations=[
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)
        ],
    )
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def test_detail_line_is_truncated():
    """The row echo goes; the primary error that names the failure stays."""
    scrubbed = scrub_pg_detail(PG_INTEGRITY_ERROR)
    assert scrubbed.startswith(PG_PRIMARY_MESSAGE)
    assert "learner@example.invalid" not in scrubbed
    assert "12d7dfc5-6f84-46db-9383-2d7079434173" not in scrubbed


def test_escaped_detail_line_is_truncated():
    """repr() turns the newline into a literal backslash-n; that form goes too."""
    scrubbed = scrub_pg_detail(repr(Exception(PG_INTEGRITY_ERROR)))
    assert PG_PRIMARY_MESSAGE in scrubbed
    assert "learner@example.invalid" not in scrubbed


def test_message_without_detail_is_unchanged():
    """A message with no DETAIL line passes through untouched."""
    message = "connection to server failed"
    assert scrub_pg_detail(message) == message


def test_hint_and_context_after_detail_are_dropped():
    """HINT and CONTEXT follow DETAIL and can quote row data too."""
    text = "boom\nDETAIL:  row data\nHINT:  try again\nCONTEXT:  SQL statement"
    scrubbed = scrub_pg_detail(text)
    assert "row data" not in scrubbed
    assert "try again" not in scrubbed
    assert "SQL statement" not in scrubbed


def test_scrubs_exception_values_logentry_and_message():
    """Every place the SDK can put an error string is covered."""
    event = {
        "exception": {"values": [{"value": PG_INTEGRITY_ERROR}]},
        "logentry": {
            "message": PG_INTEGRITY_ERROR,
            "formatted": PG_INTEGRITY_ERROR,
        },
        "message": PG_INTEGRITY_ERROR,
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_before_send_scrubs_the_event():
    """The scrub is wired into the before_send hook, not just callable."""
    event = {"exception": {"values": [{"value": PG_INTEGRITY_ERROR}]}}
    assert "learner@example.invalid" not in repr(before_send(event, {}))


def test_scrubs_breadcrumb_messages():
    """LoggingIntegration records the log message as a breadcrumb."""
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "type": "log",
                    "category": "django_scim.views",
                    "message": PG_INTEGRITY_ERROR,
                }
            ]
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_scrubs_logentry_params():
    """logger.error("...: %s", exc) puts the repr'd exception in logentry.params."""
    event = {
        "logentry": {
            "message": "Unable to complete SCIM call: %s",
            "formatted": "Unable to complete SCIM call: " + PG_INTEGRITY_ERROR,
            "params": [repr(Exception(PG_INTEGRITY_ERROR))],
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)


def test_scrubs_captured_frame_locals():
    """include_local_variables defaults to True, so repr'd frame vars carry it."""
    event = {
        "exception": {
            "values": [
                {
                    "value": "boom",
                    "stacktrace": {
                        "frames": [
                            {
                                "function": "save",
                                "vars": {
                                    "exc": repr(Exception(PG_INTEGRITY_ERROR)),
                                    "retries": 3,
                                },
                            }
                        ]
                    },
                }
            ]
        }
    }
    scrub_pg_details(event)
    assert "learner@example.invalid" not in repr(event)
    frame = event["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert frame["vars"]["retries"] == 3


def test_walk_preserves_non_string_leaves():
    """The walk must not coerce timestamps, ints or None into strings."""
    event = {
        "timestamp": 1757345533.179,
        "level": "error",
        "extra": {"count": 42, "missing": None, "flag": True},
        "message": PG_INTEGRITY_ERROR,
    }
    scrub_pg_details(event)
    assert event["timestamp"] == 1757345533.179
    assert event["extra"] == {"count": 42, "missing": None, "flag": True}
    assert "learner@example.invalid" not in event["message"]


def test_real_sdk_scrubs_params_and_local_variables(sentry_transport):
    """Go through the real SDK, which repr()s params and locals before before_send."""

    def save():
        exc = Exception(PG_INTEGRITY_ERROR)
        raise exc

    try:
        save()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("x").error("Unable to save: %s", e)  # noqa: TRY400
        sentry_sdk.capture_exception(e)
    sentry_sdk.flush()

    assert len(sentry_transport.events) == 2
    for event in sentry_transport.events:
        assert "learner@example.invalid" not in json.dumps(event)


@pytest.mark.parametrize(
    "url,transaction,scrubbed",
    [
        ("https://xpro.example/api/order_fulfillment/", None, True),
        (None, "/api/order_fulfillment/", True),
        ("https://xpro.example/api/checkout/stripe-webhook/", None, True),
        (None, "/api/checkout/stripe-webhook/", True),
        ("https://xpro.example/api/checkout/", "/api/checkout/", False),
        (None, None, False),
    ],
)
def test_scrub_request_body(url, transaction, scrubbed):
    """Only the payment processor callbacks lose their request body."""
    event = {
        "transaction": transaction,
        "request": {"url": url, "method": "POST", "data": {"email": "x"}},
    }
    scrub_request_body(event)
    assert ("data" not in event["request"]) is scrubbed
    assert event["request"]["method"] == "POST"


def test_scrub_request_body_without_request():
    """Events outside a request are left alone."""
    assert scrub_request_body({"message": "hi"}) == {"message": "hi"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "signed,prefix",
    [
        (False, B2C_REFERENCE_NUMBER_PREFIX),
        (True, B2C_REFERENCE_NUMBER_PREFIX),
        (True, B2B_REFERENCE_NUMBER_PREFIX),
    ],
)
def test_order_fulfillment_billing_details_not_sent_to_sentry(settings, signed, prefix):
    """
    No billing details reach Sentry from /api/order_fulfillment/: not from a failed
    signature check, and not from request.data or frame locals when a correctly
    signed receipt fails inside fulfill_order or fulfill_b2b_order (here, an
    unknown order).
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"
    payload = {
        "decision": "ACCEPT",
        "req_reference_number": f"{prefix}{settings.ENVIRONMENT}-999999",
        "req_bill_to_email": "learner@example.invalid",
        "signed_field_names": "decision,req_reference_number,req_bill_to_email,signed_field_names",
    }
    payload["signature"] = (
        generate_cybersource_sa_signature(payload) if signed else "not-a-real-signature"
    )
    transport = FakeTransport()
    sentry_sdk.init(
        dsn="https://k@o0.ingest.sentry.io/0",
        transport=transport,
        before_send=before_send,
        default_integrations=False,
        max_request_body_size="small",
        integrations=[
            DjangoIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
    )
    try:
        resp = Client(raise_request_exception=False).post(
            "/api/order_fulfillment/", payload
        )
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(None)

    assert resp.status_code == (500 if signed else 403)
    assert transport.events
    if signed:
        assert any("exception" in event for event in transport.events)
    for event in transport.events:
        assert "learner@example.invalid" not in json.dumps(event)


def _stripe_checkout_event(event_type, *, padded):
    """A checkout.session event carrying the buyer's billing details."""
    session = {
        "id": "cs_test_123",
        "object": "checkout.session",
        "customer_details": {
            "email": "learner@example.invalid",
            "name": "Learner Example",
            "address": {"line1": "1 Example St", "city": "Cambridge"},
        },
    }
    if padded:
        # Real checkout.session events run to several KB, past the 1,000-byte
        # "small" request body limit, so only frame locals would carry them.
        session["metadata"] = {"padding": "x" * 3000}
    return {
        "id": "evt_test_123",
        "object": "event",
        "type": event_type,
        "data": {"object": session},
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "event_type,padded,validate,expected_status",
    [
        (STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED, True, True, 500),
        (STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED, False, True, 500),
        (STRIPE_EVENT_CHECKOUT_SESSION_EXPIRED, True, True, 500),
        # No StripeWebhookSecret configured, so signature validation fails
        (STRIPE_EVENT_CHECKOUT_SESSION_COMPLETED, True, False, 401),
    ],
)
def test_stripe_webhook_billing_details_not_sent_to_sentry(  # noqa: PLR0913
    mocker, event_type, padded, validate, expected_status
):
    """
    No billing details reach Sentry from /api/checkout/stripe-webhook/: not from
    the view's event/checkout_session locals when fulfillment or cancellation
    raises, not from request.data, and not from ol-django's payload locals when
    the signature can't be validated.
    """
    body = _stripe_checkout_event(event_type, padded=padded)
    if validate:
        mocker.patch(
            "ecommerce.views.PaymentGateway.validate_processor_response",
            return_value=stripe.Event.construct_from(body, "sk_test"),
        )
        mocker.patch("ecommerce.views.fulfill_stripe_order", side_effect=Exception)
        mocker.patch("ecommerce.views.cancel_stripe_order", side_effect=Exception)
    transport = FakeTransport()
    sentry_sdk.init(
        dsn="https://k@o0.ingest.sentry.io/0",
        transport=transport,
        before_send=before_send,
        default_integrations=False,
        max_request_body_size="small",
        integrations=[
            DjangoIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
    )
    try:
        resp = Client(raise_request_exception=False).post(
            "/api/checkout/stripe-webhook/",
            json.dumps(body),
            content_type="application/json",
        )
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(None)

    assert resp.status_code == expected_status
    assert any("exception" in event for event in transport.events)
    for event in transport.events:
        assert "learner@example.invalid" not in json.dumps(event)
