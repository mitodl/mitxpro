"""
Tests for ecommerce permissions
"""

import pytest
from django.core.exceptions import ImproperlyConfigured

from ecommerce.api import generate_cybersource_sa_signature
from ecommerce.permissions import IsSignedByCyberSource


def test_has_signature(settings, mocker):
    """
    If the payload has a valid signature, it should pass the permissions test
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"

    payload = {"a": "b", "c": "d", "e": "f"}
    keys = sorted(payload.keys())
    payload["signed_field_names"] = ",".join(keys)
    payload["signature"] = generate_cybersource_sa_signature(payload)

    request = mocker.MagicMock(data=payload)
    assert IsSignedByCyberSource().has_permission(request, mocker.MagicMock()) is True


def test_has_wrong_signature(settings, mocker, caplog):
    """
    If the payload has an invalid signature, it should fail the permissions test
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"

    payload = {"a": "b", "c": "d", "e": "f", "req_reference_number": "xpro-b2c-dev-1"}
    payload["signed_field_names"] = ",".join(sorted(payload.keys()))
    payload["signature"] = "signed"
    expected_signature = generate_cybersource_sa_signature(payload)

    request = mocker.MagicMock(data=payload)
    assert IsSignedByCyberSource().has_permission(request, mocker.MagicMock()) is False

    # The log must not leak the valid signature or the payload
    assert "xpro-b2c-dev-1" in caplog.text
    assert expected_signature not in caplog.text
    assert "signed_field_names" not in caplog.text


@pytest.mark.parametrize(
    "overrides,remove",
    [
        ({"signature": "sïgned"}, None),  # non-ASCII
        ({"signature": ["signed"]}, None),  # non-string, e.g. from a JSON body
        ({}, "signature"),
        ({}, "signed_field_names"),
        ({"signed_field_names": "a,missing_field"}, None),
        ({"signed_field_names": ["a", "signed_field_names"]}, None),  # JSON list
        # A JSON "\ud800" escape decodes to a lone surrogate. In the signature the
        # ASCII check rejects it; in a signed field it can't be UTF-8 encoded.
        ({"signature": "\ud800"}, None),
        ({"a": "\ud800"}, None),
    ],
)
def test_malformed_signature_rejected(settings, mocker, overrides, remove):
    """
    Malformed or missing signature fields should fail the permissions test, not raise
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"

    payload = {"a": "b", "signed_field_names": "a,signed_field_names", "signature": ""}
    payload.update(overrides)
    if remove:
        del payload[remove]

    request = mocker.MagicMock(data=payload)
    assert IsSignedByCyberSource().has_permission(request, mocker.MagicMock()) is False


@pytest.mark.parametrize("data", [["signature"], "signature", None])
def test_non_object_body_rejected(settings, mocker, data):
    """
    A JSON body that is not an object should fail the permissions test, not raise
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"
    request = mocker.MagicMock(data=data)
    assert IsSignedByCyberSource().has_permission(request, mocker.MagicMock()) is False


@pytest.mark.parametrize(
    "key",
    [
        None,
        "",
        # What Python makes of a non-UTF-8 byte in an environment variable
        "abc\udcff",
    ],
)
def test_misconfigured_security_key_raises(settings, mocker, key):
    """
    An unset, blank or unencodable CYBERSOURCE_SECURITY_KEY is a server
    misconfiguration, so it should raise rather than reject every receipt as
    forged (or, if blank, accept forged ones)
    """
    settings.CYBERSOURCE_SECURITY_KEY = key
    payload = {"a": "b", "signed_field_names": "a,signed_field_names", "signature": "x"}
    request = mocker.MagicMock(data=payload)
    with pytest.raises(ImproperlyConfigured):
        IsSignedByCyberSource().has_permission(request, mocker.MagicMock())


def test_unexpected_signature_error_propagates(settings, mocker):
    """
    Only the expected payload errors count as a failed check. Anything else
    from the signature generator is a bug and should raise, not become a 403.
    """
    settings.CYBERSOURCE_SECURITY_KEY = "fake"
    mocker.patch(
        "ecommerce.permissions.generate_cybersource_sa_signature",
        side_effect=RuntimeError("boom"),
    )
    payload = {"a": "b", "signed_field_names": "a,signed_field_names", "signature": "x"}
    request = mocker.MagicMock(data=payload)
    with pytest.raises(RuntimeError):
        IsSignedByCyberSource().has_permission(request, mocker.MagicMock())
