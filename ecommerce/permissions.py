"""Permission classes for ecommerce"""

import hmac
import logging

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
        supplied_signature = request.data.get("signature")
        try:
            expected_signature = generate_cybersource_sa_signature(request.data)
        except (KeyError, AttributeError):
            # signed_field_names is missing, not a string, or names a missing field
            expected_signature = None
        if (
            isinstance(supplied_signature, str)
            and expected_signature is not None
            # Compare bytes: compare_digest raises TypeError on non-ASCII str
            and hmac.compare_digest(
                supplied_signature.encode(), expected_signature.encode()
            )
        ):
            return True
        # Never log the expected signature or the payload: the caller controls
        # signed_field_names, so the expected value is a valid signature for
        # their forged payload, and the payload holds billing PII.
        log.error(
            "Cybersource signature check failed for reference number %s",
            request.data.get("req_reference_number"),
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
