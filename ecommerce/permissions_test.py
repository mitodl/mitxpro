"""
Tests for ecommerce permissions
"""

import pytest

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
