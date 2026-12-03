"""Permission classes for ecommerce"""

import hmac
import logging
from collections.abc import Mapping

from django.conf import settings
from rest_framework.permissions import BasePermission

from ecommerce.api import generate_cybersource_sa_signature
from ecommerce.constants import COUPON_ADD_PERMISSION, COUPON_UPDATE_PERMISSION

log = logging.getLogger(__name__)


class IsSignedByCyberSource(BasePermission):
    """
    Confirms that the message is signed by CyberSource
    """

    def has_permission(self, request, view):  # noqa: ARG002
        """
        Returns true if request params are signed by CyberSource
        """
        # Fail loudly on a misconfigured key (unset, or not UTF-8 encodable) before
        # the try below turns encoding errors from the payload into a failed check
        settings.CYBERSOURCE_SECURITY_KEY.encode("utf-8")
        # A JSON body need not be an object; CyberSource always posts form data
        data = request.data if isinstance(request.data, Mapping) else {}
        supplied_signature = data.get("signature")
        expected_signature = None
        if isinstance(data.get("signed_field_names"), str):
            try:
                expected_signature = generate_cybersource_sa_signature(data)
            except (KeyError, UnicodeEncodeError):
                # signed_field_names names a field that isn't in the payload, or a
                # field value can't be UTF-8 encoded (a lone surrogate from JSON)
                pass
        if (
            # A valid signature is Base64, so ASCII. compare_digest raises
            # TypeError on a non-ASCII str, so reject those first.
            isinstance(supplied_signature, str)
            and supplied_signature.isascii()
            and expected_signature is not None
            and hmac.compare_digest(supplied_signature, expected_signature)
        ):
            return True
        # Never log the expected signature or the payload: the caller controls
        # signed_field_names, so the expected value is a valid signature for
        # their forged payload, and the payload holds billing PII. %r escapes
        # newlines and control characters in the caller-supplied reference number.
        log.error(
            "Cybersource signature check failed for reference number %r",
            data.get("req_reference_number"),
        )
        return False


class HasCouponPermission(BasePermission):
    """
    Custom permission to check if the user has the correct coupon permissions based on the HTTP method.
    """

    def has_permission(self, request, view):  # noqa: ARG002
        if request.method == "POST":
            return request.user.has_perm(COUPON_ADD_PERMISSION)

        if request.method in ["PUT", "GET"]:
            return request.user.has_perm(COUPON_UPDATE_PERMISSION)

        return False
