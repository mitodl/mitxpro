"""Sentry setup and configuration"""

import logging
import re
from urllib.parse import urlsplit

import sentry_sdk
from celery.exceptions import WorkerLostError
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

# these errors occur when a shutdown is happening (usually caused by a SIGTERM)
SHUTDOWN_ERRORS = (WorkerLostError, SystemExit)


# Postgres appends a DETAIL line to constraint violations that echoes the whole
# offending row -- on a users table that is the learner's name, email and
# external UUID.  psycopg puts it in str(exc), so it ships inside the exception
# value, where no SDK privacy setting reaches it: data_collection governs
# user/cookie/header capture and max_request_body_size governs request bodies,
# and neither touches exception text.
#
# The newline is matched both raw and as a literal backslash-n: the SDK repr()s
# frame locals and non-string logging params during serialization, so there the
# DETAIL line arrives as "...constraint\\nDETAIL: ..." inside a repr string.
PG_DETAIL_RE = re.compile(r"(\n|\\n)DETAIL:.*", re.DOTALL)


def scrub_pg_detail(text):
    """Truncate a Postgres error string at its DETAIL line.

    Keeps the primary message, which is what identifies the failure, and drops
    the row echo plus any HINT/CONTEXT Postgres appends after it.
    """
    return PG_DETAIL_RE.sub(
        lambda match: match.group(1) + "DETAIL:  [scrubbed]", text, count=1
    )


def scrub_pg_details(event):
    """Truncate Postgres DETAIL lines everywhere in a Sentry event.

    The row echo reaches Sentry through more fields than the exception value:
    LoggingIntegration puts the log message in a breadcrumb
    (BreadcrumbHandler._breadcrumb_from_record), logger.error("...: %s", exc)
    puts it in logentry.params (EventHandler._emit), and captured stack-frame
    locals carry it in frame vars because include_local_variables defaults to
    True (serialize_frame).  Walking the whole event covers those without
    enumerating them, and does not go stale when the SDK adds another.

    Safe to walk naively because Client._prepare_event serializes the event
    before calling before_send, so every leaf here is already a JSON
    primitive -- no live exception objects to coerce.
    """
    return _scrub_node(event)


def _scrub_node(node):
    """Recurse through the serialized event, rewriting strings in place."""
    if isinstance(node, str):
        return scrub_pg_detail(node)
    if isinstance(node, dict):
        for key, value in node.items():
            node[key] = _scrub_node(value)
        return node
    if isinstance(node, list):
        node[:] = [_scrub_node(item) for item in node]
        return node
    return node


# max_request_body_size="small" still attaches request bodies up to 1,000 bytes,
# and these carry the buyer's billing name, email and address. CyberSource posts
# every receipt (B2C and B2B) to this endpoint, and failed signature checks log an
# ERROR there. Frame locals carry the same payload whatever the body size.
SCRUBBED_REQUEST_BODY_PATHS = frozenset({"/api/order_fulfillment/"})


def scrub_request_body(event):
    """Drop the request body and frame locals from events on SCRUBBED_REQUEST_BODY_PATHS.

    Matches on the route-based transaction name, which the Django integration
    sets in the same hook that registers the processor attaching request.data
    (read from DRF's parsed body). request.url is a fallback in case
    transaction_style changes and the transaction is no longer the route.
    """
    request = event.get("request")
    if request and (
        event.get("transaction") in SCRUBBED_REQUEST_BODY_PATHS
        or urlsplit(request.get("url") or "").path in SCRUBBED_REQUEST_BODY_PATHS
    ):
        request.pop("data", None)
        # Frame locals carry the same payload, e.g. fulfill_order's request_data
        for exc in (event.get("exception") or {}).get("values") or []:
            for frame in (exc.get("stacktrace") or {}).get("frames") or []:
                frame.pop("vars", None)
    return event


def before_send(event, hint):
    """
    Filter or transform events before they're sent to Sentry

    Args:
        event (dict): event object
        hints (dict): event hints, see https://docs.sentry.io/platforms/python/#hints

    Returns:
        dict or None: returns the modified event or None to filter out the event
    """
    if "exc_info" in hint:
        _, exc_value, _ = hint["exc_info"]
        if isinstance(exc_value, SHUTDOWN_ERRORS):
            # so we don't want to report expected shutdown errors to sentry
            return None
    return scrub_pg_details(scrub_request_body(event))


def init_sentry(*, dsn, environment, version, log_level, heroku_app_name):
    """
    Initializes sentry

    Args:
        dsn (str): the sentry DSN key
        environment (str): the application environment
        version (str): the version of the application
        log_level (str): the sentry log level
        heroku_app_name (str or None): the name of the heroku review app
    """
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=version,
        before_send=before_send,
        # Incoming request bodies are collected by default (data_collection
        # http_bodies) and this is the size control on them
        # (request_body_within_bounds).  Left
        # unset it defaults to "medium", i.e. 10,000-byte bodies -- checkout,
        # B2B checkout, CyberSource order fulfillment, registration and
        # profile payloads.  Set explicitly so the choice is findable here
        # rather than in a dependency's defaults.
        max_request_body_size="small",
        # sentry-sdk 3 collects user identity, IPs and cookies by default;
        # keep the 2.x send_default_pii=False behaviour.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": ["incoming_request"],
        },
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(),
            # In 3.x `level` feeds Sentry Logs and `event_level` defaults to
            # None, so logged errors would stop creating issues.
            LoggingIntegration(
                level=None,
                event_level=logging.ERROR,
                breadcrumb_level=log_level,
            ),
        ],
    )

    if heroku_app_name:
        sentry_sdk.get_global_scope().set_tag("review_app_name", heroku_app_name)
