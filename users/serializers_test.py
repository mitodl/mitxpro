"""Tests for users.serializers"""

import pytest
from rest_framework.exceptions import ValidationError

from affiliate.factories import AffiliateFactory
from users.factories import UserFactory
from users.models import ChangeEmailRequest
from users.models import max_birth_year, min_birth_year
from users.serializers import (
    ChangeEmailRequestUpdateSerializer,
    LegalAddressSerializer,
    ProfileSerializer,
    UserSerializer,
)


@pytest.fixture
def mock_user_sync(mocker):
    """Yield a mock hubspot_xpro update task for contacts"""
    return mocker.patch("hubspot_xpro.tasks.sync_contact_with_hubspot.delay")


@pytest.fixture
def sample_address():
    """Return a legal address"""
    return {
        "first_name": "Test",
        "last_name": "User",
        "street_address_1": "11 Main Street",
        "street_address_2": "Apt # 12",
        "country": "US",
        "state_or_territory": "US-CO",
        "city": "Boulder",
        "postal_code": "80309",
    }


def test_validate_legal_address(sample_address):
    """Test that correct address data validates"""
    serializer = LegalAddressSerializer(data=sample_address)
    assert serializer.is_valid() is True


@pytest.mark.parametrize(
    "field,value,error",  # noqa: PT006
    [
        ["first_name", "", "This field may not be blank."],  # noqa: PT007
        ["last_name", "", "This field may not be blank."],  # noqa: PT007
        ["street_address", [], "street_address must be a list of street lines"],  # noqa: PT007
        [  # noqa: PT007
            "street_address",
            ["a", "b", "c", "d", "e", "f"],
            "street_address list must be 5 items or less",
        ],
        [  # noqa: PT007
            "street_address",
            ["x" * 61],
            "street_address lines must be 60 characters or less",
        ],
        ["country", "", "This field may not be blank."],  # noqa: PT007
        ["country", None, "This field may not be null."],  # noqa: PT007
        ["state_or_territory", "", "State/territory is required for United States"],  # noqa: PT007
        [  # noqa: PT007
            "state_or_territory",
            "CA-QC",
            "Quebec is not a valid state or territory of United States",
        ],
        ["city", "", "This field may not be blank."],  # noqa: PT007
        ["postal_code", "", "Postal Code is required for United States"],  # noqa: PT007
        [  # noqa: PT007
            "postal_code",
            "3082",
            "Postal Code must be in the format 'NNNNN' or 'NNNNN-NNNNN'",
        ],
    ],
)
def test_validate_required_fields_US_CA(sample_address, field, value, error):  # noqa: N802
    """Test that missing required fields causes a validation error"""
    sample_address[field] = value
    serializer = LegalAddressSerializer(data=sample_address)
    assert serializer.is_valid() is False
    assert str(serializer.errors[field][0]) == error


@pytest.mark.parametrize(
    "data,error",  # noqa: PT006
    [
        [  # noqa: PT007
            {"country": "US", "state_or_territory": "US-MA", "postal_code": "2183"},
            "Postal Code must be in the format 'NNNNN' or 'NNNNN-NNNNN'",
        ],
        [  # noqa: PT007
            {"country": "CA", "state_or_territory": "CA-BC", "postal_code": "AFA D"},
            "Postal Code must be in the format 'ANA NAN'",
        ],
    ],
)
def test_validate_postal_code_formats(sample_address, data, error):
    """Test that correct errors are shown for invalid US/CA postal code formats"""
    sample_address.update(data)
    serializer = LegalAddressSerializer(data=sample_address)
    assert serializer.is_valid() is False
    assert str(serializer.errors["postal_code"][0]) == error


@pytest.mark.parametrize("postal_code", ["K0M 2K0", "J8R 3P7", "G3G 2B7", "l6l 1c2"])
def test_valid_ca_postal_codes(sample_address, postal_code):
    """Test that validator won't show error on valid postal code for CA."""

    sample_address.update(
        {"country": "CA", "state_or_territory": "CA-BC", "postal_code": postal_code}
    )

    assert LegalAddressSerializer(data=sample_address).is_valid()


@pytest.mark.parametrize(
    "postal_code", ["0M0 2K0", "J8R P7Q", "GAG 2B7", "L6L 122", "K0M-2K0"]
)
def test_invalid_ca_postal_codes(sample_address, postal_code):
    """Test that validator will show error on invalid postal code for CA."""

    expected_error = "Postal Code must be in the format 'ANA NAN'"
    sample_address.update(
        {"country": "CA", "state_or_territory": "CA-BC", "postal_code": postal_code}
    )

    serializer = LegalAddressSerializer(data=sample_address)
    assert serializer.is_valid() is False
    assert str(serializer.errors["postal_code"][0]) == expected_error


def test_validate_optional_country_data(sample_address):
    """Test that state_or_territory and postal_code are optional for other countries besides US/CA"""
    sample_address.update(
        {"country": "FR", "state_or_territory": "", "postal_code": ""}
    )
    assert LegalAddressSerializer(data=sample_address).is_valid()


@pytest.mark.parametrize("hubspot_api_key", [None, "fake-key"])
def test_update_user_serializer(
    mock_user_sync, settings, user, sample_address, hubspot_api_key
):
    """Test that a UserSerializer can be updated properly and hubspot_xpro sync called if appropriate"""
    settings.MITOL_HUBSPOT_API_PRIVATE_TOKEN = hubspot_api_key
    serializer = UserSerializer(
        instance=user,
        data={"password": "AgJw0123", "legal_address": sample_address},
        partial=True,
    )
    assert serializer.is_valid()
    serializer.save()
    assert user.legal_address.street_address_1 == sample_address.get("street_address_1")
    if hubspot_api_key is not None:
        mock_user_sync.assert_called_with(user.id)
    else:
        mock_user_sync.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("hubspot_api_key", [None, "fake-key"])
def test_create_user_serializer(
    mock_user_sync, settings, sample_address, hubspot_api_key
):
    """Test that a UserSerializer can be created properly and hubspot_xpro sync called if appropriate"""
    settings.MITOL_HUBSPOT_API_PRIVATE_TOKEN = hubspot_api_key
    serializer = UserSerializer(
        data={
            "username": "fakename",
            "email": "fake@fake.edu",
            "password": "fakepass",
            "legal_address": sample_address,
        }
    )

    assert serializer.is_valid()
    user = serializer.save()
    if hubspot_api_key is not None:
        mock_user_sync.assert_called_with(user.id)
    else:
        mock_user_sync.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("password", "is_valid"), [("short12", False), ("longer12", True)]
)
def test_user_serializer_password_minimum_length(
    user, sample_address, password, is_valid
):
    """A password too short to sign in with is rejected when updating a user"""
    serializer = UserSerializer(
        instance=user,
        data={"password": password, "legal_address": sample_address},
        partial=True,
    )

    assert serializer.is_valid() is is_valid
    assert ("password" in serializer.errors) is not is_valid


@pytest.mark.django_db
def test_create_user_serializer_affiliate(sample_address):
    """UserSerializer should create a new affiliate tracking record if an affiliate id was passed in the context"""
    affiliate = AffiliateFactory.create()
    serializer = UserSerializer(
        data={
            "username": "fakename",
            "email": "fake@fake.edu",
            "password": "fakepass",
            "legal_address": sample_address,
        },
        context={"affiliate_id": affiliate.id},
    )
    assert serializer.is_valid()
    user = serializer.save()
    affiliate_referral_action = user.affiliate_user_actions.first()
    assert affiliate_referral_action is not None
    assert affiliate_referral_action.affiliate == affiliate
    assert affiliate_referral_action.created_user == user


def test_update_email_change_request_existing_email(user):
    """Test that update change email request gives validation error for existing user email"""
    new_user = UserFactory.create()
    change_request = ChangeEmailRequest.objects.create(
        user=user, new_email=new_user.email
    )
    serializer = ChangeEmailRequestUpdateSerializer(change_request, {"confirmed": True})

    with pytest.raises(ValidationError):  # noqa: PT012
        serializer.is_valid()
        serializer.save()


def test_create_email_change_request_same_email(user):
    """Test that update change email request gives validation error for same user email"""
    change_request = ChangeEmailRequest.objects.create(user=user, new_email=user.email)
    serializer = ChangeEmailRequestUpdateSerializer(change_request, {"confirmed": True})

    with pytest.raises(ValidationError):  # noqa: PT012
        serializer.is_valid()
        serializer.save()


@pytest.mark.parametrize("raises_error", [False, True])
def test_update_user_email(mocker, user, raises_error):
    """Test that update edx user email takes the correct action"""

    mock_update_edx_user_email = mocker.patch(
        "courseware.tasks.api.update_edx_user_email"
    )

    new_user = UserFactory.create()
    if raises_error:
        mock_update_edx_user_email.side_effect = Exception("error")
        new_email = new_user.email
    else:
        new_email = "abc@example.com"
    mock_change_edx_user_email_task = mocker.patch(
        "courseware.tasks.change_edx_user_email_async"
    )

    change_request = ChangeEmailRequest.objects.create(user=user, new_email=new_email)
    serializer = ChangeEmailRequestUpdateSerializer(change_request, {"confirmed": True})
    try:
        serializer.is_valid()
        serializer.save()
    except ValidationError:
        pass

    if raises_error:
        mock_update_edx_user_email.assert_not_called()
    else:
        mock_update_edx_user_email.assert_called_once_with(user)
    mock_change_edx_user_email_task.apply_async.assert_not_called()


def test_legal_address_serializer_invalid_name(sample_address):
    """Test that LegalAddressSerializer raises an exception if any if the first or last name is not valid"""

    # To make sure that this test isn't flaky, Checking all the character and sequences that should match our name regex

    # Case 1: Make sure that invalid character(s) doesn't exist within the name
    for invalid_character in "~!@&)(+:'.?/,`-":
        # Replace the invalid character on 3 different places within name for rigorous testing of this case
        sample_address["first_name"] = (
            f"{invalid_character}First{invalid_character} Name{invalid_character}"
        )
        sample_address["last_name"] = (
            f"{invalid_character}Last{invalid_character} Name{invalid_character}"
        )
        serializer = LegalAddressSerializer(data=sample_address)
        with pytest.raises(ValidationError):
            serializer.is_valid(raise_exception=True)

    # Case 2: Make sure that name doesn't start with valid special character(s)
    # These characters are valid for a name but they shouldn't be at the start
    for valid_character in '^/$#*=[]`%_;<>{}"|':
        sample_address["first_name"] = f"{valid_character}First"
        sample_address["last_name"] = f"{valid_character}Last"
        serializer = LegalAddressSerializer(data=sample_address)
        with pytest.raises(ValidationError):
            serializer.is_valid(raise_exception=True)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("birth_year", "is_valid"),
    [
        (lambda: min_birth_year() - 1, False),
        (min_birth_year, True),
        (max_birth_year, True),
        (lambda: max_birth_year() + 1, False),
    ],
)
def test_profile_serializers_birth_year_range(user, birth_year, is_valid):
    """
    Both serializers that save birth_year (registration and profile edit) only
    accept birth years for users aged 13 to 120
    """
    serializer = ProfileSerializer(
        instance=user.profile,
        data={
            "birth_year": str(birth_year()),
            "gender": "f",
            "company": "MIT",
            "job_title": "QA Tester",
        },
    )
    expected_error = (
        f"Birth year must be between {min_birth_year()} and {max_birth_year()}."
    )
    assert serializer.is_valid() is is_valid
    if not is_valid:
        assert serializer.errors["birth_year"] == [expected_error]

    user_serializer = UserSerializer(
        instance=user,
        data={"profile": {"birth_year": birth_year()}},
        partial=True,
    )
    assert user_serializer.is_valid() is is_valid
    if not is_valid:
        assert user_serializer.errors["profile"]["birth_year"] == [expected_error]
