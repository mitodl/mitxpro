"""
Sync external course API tests
"""

import json
import logging
import random
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import IntegrityError
from wagtail.test.utils.wagtail_factories import ImageFactory

from cms.factories import (
    CertificatePageFactory,
    CourseIndexPageFactory,
    ExternalCoursePageFactory,
    HomePageFactory,
)
from cms.models import CertificatePage
from courses.factories import CourseFactory, CourseRunFactory, PlatformFactory
from courses.models import Course, CourseLanguage, CourseRun
from courses.sync_external_courses.external_course_sync_api import (
    EMERITUS_PLATFORM_NAME,
    GLOBAL_ALUMNI_PLATFORM_NAME,
    EmeritusKeyMap,
    ExternalCourse,
    GlobalAlumniKeyMap,
    create_learning_outcomes_page,
    create_or_update_certificate_page,
    create_or_update_external_course_page,
    create_or_update_external_course_run,
    create_or_update_product_and_product_version,
    create_who_should_enroll_in_page,
    fetch_external_courses,
    generate_external_course_run_courseware_id,
    generate_external_course_run_tag,
    parse_external_course_data_str,
    save_page_revision,
    update_external_course_runs,
    deactivate_missing_course_runs,
    validate_courserun_dates,
)
from ecommerce.factories import ProductFactory, ProductVersionFactory
from mitxpro.test_utils import MockResponse
from mitxpro.utils import clean_url, strip_datetime, now_in_utc


@pytest.fixture
def external_course_data(request):
    """
    External Course data with Future dates.
    """
    with Path(
        "courses/sync_external_courses/test_data/batch_test.json"
    ).open() as test_data_file:
        external_course_data = json.load(test_data_file)["rows"][0]

    params = request.param
    platform = params.get("platform", EMERITUS_PLATFORM_NAME)
    if platform == EMERITUS_PLATFORM_NAME:
        external_course_data["course_run_code"] = "MO-DBIP.ELE-99-09#1"
    elif platform == GLOBAL_ALUMNI_PLATFORM_NAME:
        external_course_data["course_run_code"] = "MXP-DBIP.ELE-99-09#1"
        external_course_data.pop("ceu", None)

    external_course_data["start_date"] = "2099-09-30"
    external_course_data["end_date"] = "2099-11-30"
    return external_course_data


@pytest.fixture
def external_expired_course_data(external_course_data):
    """
    External course JSON with expired dates.
    """
    expired_external_course_json = external_course_data.copy()
    expired_external_course_json["start_date"] = (
        datetime.now() - timedelta(days=2)  # noqa: DTZ005
    ).strftime("%Y-%m-%d")
    expired_external_course_json["end_date"] = (
        datetime.now() - timedelta(days=1)  # noqa: DTZ005
    ).strftime("%Y-%m-%d")
    return expired_external_course_json


@pytest.fixture
def external_course_with_bad_data(external_course_data):
    """
    External course JSON with bad data, i.e. program_name, course_code, course_run_code is null.
    """
    bad_data_external_course_json = external_course_data.copy()
    bad_data_external_course_json["program_name"] = None
    return bad_data_external_course_json


@pytest.fixture
def external_course_data_with_null_price(external_course_data):
    """
    External course JSON with null price.
    """
    external_course_json = external_course_data.copy()
    external_course_json["list_price"] = None
    return external_course_json


@pytest.fixture
def external_course_data_with_non_usd_price(external_course_data):
    """
    External course JSON with non USD price.
    """
    external_course_json = external_course_data.copy()
    external_course_json["list_currency"] = "INR"
    external_course_json["course_run_code"] = (
        f"{external_course_data['course_run_code'].split('-')[0]}-INRC-98-10#1"
    )
    return external_course_json


def get_keymap(run_code):
    return EmeritusKeyMap() if run_code.startswith("MO") else GlobalAlumniKeyMap()


def get_platform(run_code):
    return (
        EMERITUS_PLATFORM_NAME
        if run_code.startswith("MO")
        else GLOBAL_ALUMNI_PLATFORM_NAME
    )


@pytest.mark.parametrize(
    ("external_course_run_code", "expected_course_run_tag"),
    [
        ("MO-EOB-18-01#1", "18-01-1"),
        ("MXP-EOB-18-01#1", "18-01-1"),
        ("MO-EOB-08-01#1", "08-01-1"),
        ("MXP-EOB-08-01#1", "08-01-1"),
        ("MO-EOB-08-12#1", "08-12-1"),
        ("MXP-EOB-08-12#1", "08-12-1"),
        ("MO-EOB-18-01#12", "18-01-12"),
        ("MXP-EOB-18-01#12", "18-01-12"),
        ("MO-EOB-18-01#212", "18-01-212"),
        ("MXP-EOB-18-01#212", "18-01-212"),
    ],
)
def test_generate_external_course_run_tag(
    external_course_run_code, expected_course_run_tag
):
    """
    Tests that `generate_external_course_run_tag` generates the expected course tag for External Course Run Codes.
    """
    assert (
        generate_external_course_run_tag(external_course_run_code)
        == expected_course_run_tag
    )


@pytest.mark.parametrize(
    ("course_readable_id", "course_run_tag", "expected_course_run_courseware_id"),
    [
        ("course-v1:xPRO+EOB", "18-01#1", "course-v1:xPRO+EOB+18-01#1"),
        ("course-v1:xPRO+EOB", "08-01#1", "course-v1:xPRO+EOB+08-01#1"),
        ("course-v1:xPRO+EOB", "18-01#12", "course-v1:xPRO+EOB+18-01#12"),
        ("course-v1:xPRO+EOB", "18-01#212", "course-v1:xPRO+EOB+18-01#212"),
    ],
)
def test_generate_external_course_run_courseware_id(
    course_readable_id, course_run_tag, expected_course_run_courseware_id
):
    """
    Test that `generate_external_course_run_courseware_id` returns the expected courseware_id for the given
    course run tag and course readable id.
    """
    assert (
        generate_external_course_run_courseware_id(course_run_tag, course_readable_id)
        == expected_course_run_courseware_id
    )


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    (
        "create_course_page",
        "publish_page",
        "is_live_and_draft",
        "create_image",
        "test_image_name_without_extension",
        "has_language",
    ),
    [
        (True, False, False, True, True, True),
        (True, True, True, True, False, True),
        (True, True, False, True, False, True),
        (False, False, False, False, False, False),
    ],
)
@pytest.mark.django_db
def test_create_or_update_external_course_page(  # noqa: PLR0913, C901
    create_course_page,
    publish_page,
    is_live_and_draft,
    create_image,
    test_image_name_without_extension,
    external_course_data,
    has_language,
):
    """
    Test that `create_or_update_external_course_page` creates a new course or updates the existing.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    course_index_page = CourseIndexPageFactory.create(parent=home_page, title="Courses")
    course = CourseFactory.create(is_external=True, page=None)

    if test_image_name_without_extension:
        external_course_data["image_name"] = external_course_data["image_name"].split(
            "."
        )[0]

    if create_image:
        ImageFactory.create(title=external_course_data["image_name"])

    if create_course_page:
        external_course_page = ExternalCoursePageFactory.create(
            course=course,
            title=external_course_data["program_name"],
            external_marketing_url="",
            duration="",
            description="",
            background_image=None,
            thumbnail_image=None,
        )
        if publish_page:
            external_course_page.save_revision().publish()
            if is_live_and_draft:
                external_course_page.title = external_course_page.title + " Draft"
                external_course_page.save_revision()
        else:
            external_course_page.unpublish()

    keymap = get_keymap(external_course_data["course_run_code"])

    # Explicitly remove the language key from the dictionary to test the case where the language is not present
    if not has_language:
        external_course_data.pop("language")

    external_course_page, course_page_created, course_page_updated, _ = (
        create_or_update_external_course_page(
            course_index_page,
            course,
            ExternalCourse(external_course_data, keymap=keymap),
            keymap=keymap,
        )
    )
    external_course_page = external_course_page.revisions.last().as_object()

    assert external_course_page.external_marketing_url == clean_url(
        external_course_data["landing_page_url"]
    )
    assert external_course_page.course == course
    assert (
        external_course_page.duration == f"{external_course_data['total_weeks']} Weeks"
    )
    assert external_course_page.min_weeks == external_course_data["total_weeks"]
    assert external_course_page.max_weeks == external_course_data["total_weeks"]
    assert external_course_page.description == external_course_data["description"]
    assert course_page_created == (not create_course_page)
    assert course_page_updated == create_course_page

    if create_course_page and not publish_page:
        assert external_course_page.has_unpublished_changes
        assert not external_course_page.live

    if is_live_and_draft:
        assert external_course_page.has_unpublished_changes
        assert external_course_page.live
        assert (
            external_course_page.title
            == external_course_data["program_name"] + " Draft"
        )
    else:
        assert external_course_page.title == external_course_data["program_name"]

    if create_image:
        assert (
            external_course_page.background_image.title
            == external_course_data["image_name"]
        )
        assert (
            external_course_page.thumbnail_image.title
            == external_course_data["image_name"]
        )

    # Check if the language is set correctly if it is present in the external course data, otherwise it should be English
    if has_language:
        assert external_course_page.language.name == external_course_data["language"]
    else:
        assert external_course_page.language.name == "English"


@pytest.mark.parametrize(
    "external_course_data", [{"platform": EMERITUS_PLATFORM_NAME}], indirect=True
)
@pytest.mark.parametrize(
    ("existing_cert_page", "publish_certificate", "is_live_and_draft"),
    [
        (True, False, False),
        (True, True, True),
        (True, True, False),
        (False, False, False),
    ],
)
@pytest.mark.django_db
def test_create_or_update_certificate_page(
    external_course_data, existing_cert_page, publish_certificate, is_live_and_draft
):
    """
    Tests that `create_or_update_certificate_page` updates the CEUs and does not change the draft or live state.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    course_index_page = CourseIndexPageFactory.create(parent=home_page, title="Courses")
    course = CourseFactory.create(is_external=True, page=None)
    external_course_page = ExternalCoursePageFactory.create(
        parent=course_index_page,
        course=course,
        title=external_course_data["program_name"],
        external_marketing_url="",
        duration="",
        description="",
    )
    if existing_cert_page:
        certificate_page = CertificatePageFactory.create(
            parent=external_course_page, CEUs=None
        )
        if publish_certificate:
            certificate_page.save_revision().publish()
            if is_live_and_draft:
                certificate_page.CEUs = Decimal("1.2")
                certificate_page.save_revision()
        else:
            certificate_page.unpublish()

    keymap = get_keymap(external_course_data["course_run_code"])
    certificate_page, is_created, is_updated = create_or_update_certificate_page(
        external_course_page,
        ExternalCourse(external_course_data, keymap=keymap),
    )
    certificate_page = certificate_page.revisions.last().as_object()
    assert certificate_page.CEUs == Decimal(str(external_course_data["ceu"]))
    assert is_created == (not existing_cert_page)
    assert is_updated == existing_cert_page

    if publish_certificate and is_live_and_draft:
        assert certificate_page.has_unpublished_changes

    if publish_certificate or is_live_and_draft:
        assert certificate_page.live


@pytest.mark.parametrize(
    "external_course_vendor_keymap", [EmeritusKeyMap, GlobalAlumniKeyMap]
)
@pytest.mark.django_db
def test_create_who_should_enroll_in_page(external_course_vendor_keymap):
    """
    Tests that `create_who_should_enroll_in_page` creates the `WhoShouldEnrollPage`.
    """
    course_page = ExternalCoursePageFactory.create()
    who_should_enroll_str = (
        "The program is ideal for:\r\n●       Early-career IT professionals, network engineers, "
        "and system administrators wanting to gain a comprehensive overview of cybersecurity and "
        "fast-track their career progression\r\n●       IT project managers and engineers keen on "
        "gaining the ability to think critically about the threat landscape, including "
        "vulnerabilities in cybersecurity, and upgrading their resume for career "
        "advancement\r\n●       Mid- or later-career professionals seeking a career change and "
        "looking to add critical cybersecurity knowledge and foundational lessons to their resume"
    )
    create_who_should_enroll_in_page(
        course_page,
        parse_external_course_data_str(who_should_enroll_str),
        keymap=external_course_vendor_keymap(),
    )
    assert parse_external_course_data_str(who_should_enroll_str) == [
        item.value.source for item in course_page.who_should_enroll.content
    ]
    assert course_page.who_should_enroll is not None


@pytest.mark.parametrize(
    "external_course_vendor_keymap", [EmeritusKeyMap, GlobalAlumniKeyMap]
)
@pytest.mark.django_db
def test_create_learning_outcomes_page(external_course_vendor_keymap):
    """
    Tests that `create_learning_outcomes_page` creates the `LearningOutcomesPage`.
    """
    course_page = ExternalCoursePageFactory.create()
    learning_outcomes_str = (
        "This program will enable you to:\r\n●       Gain an overview of cybersecurity risk "
        "management, including its foundational concepts and relevant regulations\r\n●       "
        "Explore the domains covering various aspects of cloud technology\r\n●       "
        "Learn adversary tactics and techniques that are utilized as the foundational development "
        "of specific threat models and methodologies\r\n●       Understand the guidelines for "
        "organizations to prepare themselves against cybersecurity attacks"
    )
    create_learning_outcomes_page(
        course_page,
        parse_external_course_data_str(learning_outcomes_str),
        keymap=external_course_vendor_keymap(),
    )
    assert parse_external_course_data_str(learning_outcomes_str) == [
        item.value for item in course_page.outcomes.outcome_items
    ]
    assert course_page.outcomes is not None


@pytest.mark.parametrize(
    ("data_str", "expected"),
    [
        (
            "This program will enable you to:\r\n●       Gain an overview of cybersecurity risk "
            "management\r\n●       Explore the domains covering cloud technology",
            [
                "Gain an overview of cybersecurity risk management",
                "Explore the domains covering cloud technology",
            ],
        ),
        (
            "The program will equip you to:\n\n•        Develop an AI strategy\n\n"
            "•        Design a data strategy\n\n",
            ["Develop an AI strategy", "Design a data strategy"],
        ),
        (
            "•\tIntegrate AI into your strategy\r\n•\tAddress AI risks\r\n",
            ["Integrate AI into your strategy", "Address AI risks"],
        ),
        (
            "The program is ideal for:\r\n●       Technical professionals\r\n"
            "Prerequisites for the program: A basic understanding of AI.\r",
            ["Technical professionals"],
        ),
        (
            "This course will enable you to:          -Explore deep neural networks.\n\n"
            "-Experiment with deep learning models.",
            ["Explore deep neural networks.", "Experiment with deep learning models."],
        ),
        (
            "The program is designed for leaders.\r\n\r\nThe program is beneficial for:"
            "\r\n\r\nHealthcare leaders\r\n\r\nProduct and R&D leaders",
            ["Healthcare leaders", "Product and R&D leaders"],
        ),
        ("The AI for Senior Executives program is ideal for leaders.", []),
        ("Ideal for:\nLeaders\nManagers\nNote:", ["Leaders", "Managers"]),
        ("Ideal for:\nLeaders\nSenior executives:\nManagers", ["Leaders", "Managers"]),
        (
            "• The program is designed for leaders. It is ideal for:\n\n"
            "• Senior executives\n\n• Team leaders",
            ["Senior executives", "Team leaders"],
        ),
        ("Ideal for:\n•\n• Leaders", ["Leaders"]),
        (
            "Ideal for:\n• Self-driving car teams - all levels",
            ["Self-driving car teams - all levels"],
        ),
    ],
)
def test_parse_external_course_data_str(data_str, expected):
    """
    Tests that `parse_external_course_data_str` keeps only the list items across the API's text formats.
    """
    assert parse_external_course_data_str(data_str) == expected


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("create_existing_course_run", "empty_dates", "is_live"),
    [
        (True, True, True),
        (True, False, True),
        (False, False, True),
        (True, False, False),
    ],
)
@pytest.mark.django_db
def test_create_or_update_external_course_run(
    create_existing_course_run, empty_dates, external_course_data, is_live
):
    """
    Tests that `create_or_update_external_course_run` creates or updates a course run
    """
    keymap = get_keymap(external_course_data["course_run_code"])
    external_course = ExternalCourse(external_course_data, keymap=keymap)
    course = CourseFactory.create(page=None)
    if create_existing_course_run:
        run = CourseRunFactory.create(
            course=course,
            external_course_run_id=external_course.course_run_code,
            enrollment_start=None,
            enrollment_end=None,
            expiration_date=None,
            live=is_live,
            force_insert=True,
        )
        if empty_dates:
            CourseRun.objects.filter(id=run.id).update(start_date=None, end_date=None)

    run, run_created, run_updated = create_or_update_external_course_run(
        course, external_course
    )
    course_runs = course.courseruns.all()
    course_run_courseware_id = generate_external_course_run_courseware_id(
        external_course.course_run_tag, course.readable_id
    )

    assert len(course_runs) == 1
    assert run.course == course
    assert run_created == (not create_existing_course_run)
    assert run_updated == create_existing_course_run
    if create_existing_course_run:
        expected_data = {
            "external_course_run_id": external_course.course_run_code,
            "start_date": external_course.start_date,
            "end_date": external_course.end_date,
            "enrollment_end": external_course.enrollment_end,
            "live": True,
        }
    else:
        expected_data = {
            "title": external_course.course_title,
            "external_course_run_id": external_course.course_run_code,
            "courseware_id": course_run_courseware_id,
            "run_tag": external_course.course_run_tag,
            "start_date": external_course.start_date,
            "end_date": external_course.end_date,
            "enrollment_end": external_course.enrollment_end,
            "live": True,
        }
    for attr_name, expected_value in expected_data.items():
        assert getattr(course_runs[0], attr_name) == expected_value


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("has_enrollment_end_key", "enrollment_end_date", "expected_enrollment_end"),
    [
        (True, "2099-10-15", "2099-10-15"),
        (True, None, "2099-10-07"),  # start_date + 7 days
        (False, None, "2099-10-07"),
    ],
)
@pytest.mark.django_db
def test_enrollment_end_logic(
    external_course_data,
    has_enrollment_end_key,
    enrollment_end_date,
    expected_enrollment_end,
):
    """
    Tests that ExternalCourse.enrollment_end is set correctly
    based on the presence of enrollment_end_date or falls back to start_date + 7 days.
    """
    if has_enrollment_end_key:
        external_course_data["enrollment_end_date"] = enrollment_end_date
    elif "enrollment_end_date" in external_course_data:
        del external_course_data["enrollment_end_date"]

    keymap = get_keymap(external_course_data["course_run_code"])
    external_course = ExternalCourse(external_course_data, keymap=keymap)

    assert (
        external_course.enrollment_end.strftime(keymap.date_format)
        == expected_enrollment_end
    )


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize("create_existing_data", [True, False])
@pytest.mark.django_db
def test_update_external_course_runs(  # noqa: PLR0915, PLR0913
    mocker,
    external_course_data,
    create_existing_data,
    external_expired_course_data,
    external_course_with_bad_data,
    external_course_data_with_null_price,
    external_course_data_with_non_usd_price,
):
    """
    Tests that `update_external_course_runs` creates new courses and updates existing.
    """
    with Path(
        "courses/sync_external_courses/test_data/batch_test.json"
    ).open() as test_data_file:
        external_course_runs = json.load(test_data_file)["rows"]

    platform_name = get_platform(external_course_data["course_run_code"])
    platform = PlatformFactory.create(name=platform_name)

    if create_existing_data:
        for run in random.sample(external_course_runs, len(external_course_runs) // 2):
            course = CourseFactory.create(
                title=run["program_name"],
                platform=platform,
                external_course_id=run["course_code"],
                page=None,
                is_external=True,
            )
            course_run = CourseRunFactory.create(
                course=course,
                external_course_run_id=run["course_run_code"],
                enrollment_start=None,
                enrollment_end=None,
                expiration_date=None,
                force_insert=True,
            )

            home_page = HomePageFactory.create(
                title="Home Page", subhead="<p>subhead</p>"
            )
            CourseIndexPageFactory.create(parent=home_page, title="Courses")
            course_page = ExternalCoursePageFactory.create(
                course=course,
                title=run["program_name"],
                external_marketing_url="",
                duration="",
                description="",
            )
            CertificatePageFactory.create(
                parent=course_page, CEUs=Decimal("1.0"), partner_logo=None
            )
            product = ProductFactory.create(content_object=course_run)
            ProductVersionFactory.create(product=product, price=run["list_price"])

    external_course_runs.append(external_expired_course_data)
    external_course_runs.append(external_course_with_bad_data)
    external_course_runs.append(external_course_data_with_null_price)
    external_course_runs.append(external_course_data_with_non_usd_price)
    keymap = get_keymap(external_course_data["course_run_code"])
    mock_validate_courserun_dates = mocker.patch(
        "courses.sync_external_courses.external_course_sync_api.validate_courserun_dates",
        side_effect=validate_courserun_dates,
    )
    stats_collector = update_external_course_runs(external_course_runs, keymap=keymap)
    stats = stats_collector.get_unformatted_stats()
    courses = Course.objects.filter(platform=platform)

    start_date = strip_datetime(external_course_data["start_date"], keymap.date_format)
    end_date = strip_datetime(
        external_course_data["end_date"], keymap.date_format
    ).replace(hour=23, minute=59)
    mock_validate_courserun_dates.assert_called_with(
        start_date,
        end_date,
        start_date
        + timedelta(days=7),  # enrollment_end = start_date + 7 for external courses
    )
    num_courses_created = 2 if create_existing_data else 4
    num_existing_courses = 2 if create_existing_data else 0
    num_course_runs_created = 3 if create_existing_data else 5
    num_course_runs_updated = 2 if create_existing_data else 0
    num_course_pages_created = 2 if create_existing_data else 4
    num_course_pages_updated = 2 if create_existing_data else 0
    num_products_created = 2 if create_existing_data else 4
    num_product_versions_created = 2 if create_existing_data else 4
    assert len(courses) == 4
    assert len(stats["course_runs_skipped"]) == 2
    assert len(stats["course_runs_with_invalid_dates"]) == 1
    assert len(stats["courses_created"]) == num_courses_created
    assert len(stats["existing_courses"]) == num_existing_courses
    assert len(stats["course_runs_created"]) == num_course_runs_created
    assert len(stats["course_runs_updated"]) == num_course_runs_updated
    assert len(stats["course_pages_created"]) == num_course_pages_created
    assert len(stats["course_pages_updated"]) == num_course_pages_updated
    assert len(stats["products_created"]) == num_products_created
    assert len(stats["product_versions_created"]) == num_product_versions_created
    assert len(stats["course_runs_without_prices"]) == 1

    skipped_codes = {item.code for item in stats["course_runs_skipped"]}
    invalid_dates_codes = {
        item.code for item in stats["course_runs_with_invalid_dates"]
    }
    for external_course_run in external_course_runs:
        if (
            external_course_run["course_run_code"] in skipped_codes
            or external_course_run["course_run_code"] in invalid_dates_codes
        ):
            continue

        course = Course.objects.filter(
            platform=platform,
            external_course_id=external_course_run["course_code"],
            is_external=True,
        ).first()
        assert course is not None
        assert (
            course.courseruns.filter(
                external_course_run_id=external_course_run["course_run_code"]
            ).count()
            == 1
        )
        assert hasattr(course, "externalcoursepage")
        assert (
            course.courseruns.filter(
                external_course_run_id=external_course_run["course_run_code"]
            )
            .first()
            .current_price
            == external_course_run["list_price"]
        )

        course_page = course.externalcoursepage
        if external_course_run["program_for"]:
            assert course_page.who_should_enroll is not None
        if external_course_run["learning_outcomes"]:
            assert course_page.outcomes is not None
        if external_course_run.get("ceu", ""):
            certificate_page = course_page.get_child_page_of_type_including_draft(
                CertificatePage
            )
            assert certificate_page
            assert certificate_page.CEUs == Decimal(str(external_course_run["ceu"]))


@pytest.mark.parametrize(
    "external_course_vendor_keymap", [EmeritusKeyMap, GlobalAlumniKeyMap]
)
def test_fetch_external_courses_success(
    settings, mocker, external_course_vendor_keymap
):
    """
    Tests that `fetch_external_courses` makes the required calls to the `Emeritus` API. Tests the success scenario.

    Here is the expected flow:
        1. Make a get request to get a list of reports.
        2. Make a post request for the `Batch` report.
        3. If the results are not ready, wait for the job to complete and make a get request to check the status.
        4. If the results are ready after the post request, return the results.
        5. If job status is 1 or 2, it is in progress. Wait for 2 seconds and make a get request for Job status.
        6. If job status is 3, the results are ready, make a get request to collect the results and return the data.
    """
    settings.EXTERNAL_COURSE_SYNC_API_BASE_URL = (
        "https://test_external_course_sync_api.io"
    )
    settings.EXTERNAL_COURSE_SYNC_API_KEY = "test_EXTERNAL_COURSE_SYNC_API_KEY"
    settings.EXTERNAL_COURSE_SYNC_API_REQUEST_TIMEOUT = 60

    mock_get = mocker.patch(
        "courses.sync_external_courses.external_course_sync_api_client.requests.get"
    )
    mock_post = mocker.patch(
        "courses.sync_external_courses.external_course_sync_api_client.requests.post"
    )

    with Path(
        "courses/sync_external_courses/test_data/batch_test.json"
    ).open() as test_data_file:
        external_course_runs = json.load(test_data_file)

    keymap = external_course_vendor_keymap()
    batch_query = {
        "id": 77,
        "name": keymap.report_names[0],
    }
    mock_get.side_effect = [
        MockResponse({"results": [batch_query]}),
        MockResponse({"job": {"status": 1}}),
        MockResponse({"job": {"status": 2}}),
        MockResponse({"job": {"status": 3, "query_result_id": 1}}),
        MockResponse({"query_result": {"data": external_course_runs}}),
    ]
    mock_post.side_effect = [MockResponse({"job": {"id": 1}})]

    actual_course_runs = fetch_external_courses(keymap=keymap)

    mock_get.assert_any_call(
        "https://test_external_course_sync_api.io/api/queries?api_key=test_EXTERNAL_COURSE_SYNC_API_KEY",
        timeout=60,
    )
    mock_post.assert_called_once()
    mock_get.assert_any_call(
        "https://test_external_course_sync_api.io/api/jobs/1?api_key=test_EXTERNAL_COURSE_SYNC_API_KEY",
        timeout=60,
    )
    mock_get.assert_any_call(
        "https://test_external_course_sync_api.io/api/query_results/1?api_key=test_EXTERNAL_COURSE_SYNC_API_KEY",
        timeout=60,
    )
    assert actual_course_runs == external_course_runs["rows"]


@pytest.mark.parametrize(
    "external_course_vendor_keymap", [EmeritusKeyMap, GlobalAlumniKeyMap]
)
def test_fetch_external_courses_error(
    settings, mocker, caplog, external_course_vendor_keymap
):
    """
    Tests that `fetch_external_courses` specific calls to the External Course Sync API and Fails for Job status 3 and 4.
    """
    settings.EXTERNAL_COURSE_SYNC_API_BASE_URL = (
        "https://test_external_course_sync_api.com"
    )
    settings.EXTERNAL_COURSE_SYNC_API_KEY = "test_EXTERNAL_COURSE_SYNC_API_KEY"
    mock_get = mocker.patch(
        "courses.sync_external_courses.external_course_sync_api_client.requests.get"
    )
    mock_post = mocker.patch(
        "courses.sync_external_courses.external_course_sync_api_client.requests.post"
    )

    keymap = external_course_vendor_keymap()
    batch_query = {
        "id": 77,
        "name": keymap.report_names[0],
    }
    mock_get.side_effect = [
        MockResponse({"results": [batch_query]}),
        MockResponse({"job": {"status": 1}}),
        MockResponse({"job": {"status": 2}}),
        MockResponse({"job": {"status": 4}}),
    ]
    mock_post.side_effect = [MockResponse({"job": {"id": 1}})]
    with caplog.at_level(logging.ERROR):
        fetch_external_courses(keymap=keymap)
    assert "Job failed!" in caplog.text
    assert "Something unexpected happened!" in caplog.text


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    (
        "create_existing_product",
        "existing_price",
        "new_price",
        "expected_price",
        "expected_product_created",
        "expected_product_version_created",
        "existing_product_is_active",
    ),
    [
        (True, None, float(100), float(100), False, True, True),
        (False, None, float(100), float(100), True, True, True),
        (True, float(100), float(100), float(100), False, False, True),
        (True, float(100), float(111), float(111), False, True, True),
        (True, float(100), float(100), float(100), False, True, False),
    ],
)
@pytest.mark.django_db
def test_create_or_update_product_and_product_version(  # noqa: PLR0913
    external_course_data,
    create_existing_product,
    existing_price,
    new_price,
    expected_price,
    expected_product_created,
    expected_product_version_created,
    existing_product_is_active,
):
    """
    Tests that `create_or_update_product_and_product_version` creates or updates products and versions as required.
    """
    external_course_data["list_price"] = new_price

    keymap = get_keymap(external_course_data["course_run_code"])
    platform_name = get_platform(external_course_data["course_run_code"])
    external_course = ExternalCourse(external_course_data, keymap=keymap)
    platform = PlatformFactory.create(name=platform_name)
    course = CourseFactory.create(
        external_course_id=external_course.course_code,
        platform=platform,
        is_external=True,
        page=None,
        title=external_course.course_title,
        readable_id=external_course.course_readable_id,
        live=True,
    )
    course_run, _, _ = create_or_update_external_course_run(course, external_course)

    if create_existing_product:
        product = ProductFactory.create(
            content_object=course_run, is_active=existing_product_is_active
        )

        if existing_price:
            ProductVersionFactory.create(product=product, price=existing_price)

    product_created, version_created = create_or_update_product_and_product_version(
        external_course, course_run
    )
    assert course_run.current_price == expected_price
    assert product_created == expected_product_created
    assert version_created == expected_product_version_created
    assert course_run.products.first().latest_version.description
    assert course_run.products.first().latest_version.text_id
    assert course_run.products.first().is_active


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("is_draft_page", "has_unpublished_changes"),
    [
        (True, True),
        (True, False),
        (False, True),
        (False, False),
    ],
)
def test_save_page_revision(is_draft_page, has_unpublished_changes):
    """
    Tests that `save_page_revision` saves a revision and publishes the page if needed.
    """
    external_course_page = ExternalCoursePageFactory.create()
    revision = external_course_page.save_revision()
    if is_draft_page:
        external_course_page.unpublish()
    else:
        revision.publish()

    if has_unpublished_changes:
        external_course_page.external_marketing_url = ""
        external_course_page.save_revision()

    latest_revision = external_course_page.get_latest_revision_as_object()
    latest_revision.external_marketing_url = "https://test-external-course-sync-api.io/Internet-of-things-iot-design-and-applications"
    # The revision is published only when the page had no unpublished changes
    # before saving; otherwise it is kept as a draft.
    expected_draft = external_course_page.has_unpublished_changes
    published = save_page_revision(external_course_page, latest_revision)

    assert external_course_page.live == (not is_draft_page)
    assert published is (not expected_draft)

    if has_unpublished_changes:
        assert external_course_page.has_unpublished_changes


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("title", "course_code", "course_run_code", "is_valid", "msg"),
    [
        (
            "Internet of Things (IoT): Design and Applications     ",
            "MO-DBIP",
            "MO-DBIP.ELE-99-07#1",
            True,
            None,
        ),
        (
            "Internet of Things (IoT): Design and Applications     ",
            "MXP-DBIP",
            "MXP-DBIP.ELE-99-07#1",
            True,
            None,
        ),
        (
            "",
            "MO-DBIP",
            "MO-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_title",
        ),
        (
            "",
            "MXP-DBIP",
            "MXP-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_title",
        ),
        (
            None,
            "MO-DBIP",
            "MO-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_title",
        ),
        (
            None,
            "MXP-DBIP",
            "MXP-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_title",
        ),
        (
            "    Internet of Things (IoT): Design and Applications   ",
            "",
            "MO-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_code",
        ),
        (
            "    Internet of Things (IoT): Design and Applications   ",
            "",
            "MXP-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_code",
        ),
        (
            "    Internet of Things (IoT): Design and Applications",
            None,
            "MO-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_code",
        ),
        (
            "    Internet of Things (IoT): Design and Applications",
            None,
            "MXP-DBIP.ELE-99-07#1",
            False,
            "Missing required field course_code",
        ),
        (
            "Internet of Things (IoT): Design and Applications",
            "MO-DBIP",
            "",
            False,
            "Missing required field course_run_code",
        ),
        (
            "Internet of Things (IoT): Design and Applications",
            "MXP-DBIP",
            "",
            False,
            "Missing required field course_run_code",
        ),
        (
            "Internet of Things (IoT): Design and Applications",
            "MO-DBIP",
            None,
            False,
            "Missing required field course_run_code",
        ),
        (
            "Internet of Things (IoT): Design and Applications",
            "MXP-DBIP",
            None,
            False,
            "Missing required field course_run_code",
        ),
        (
            "",
            "",
            "",
            False,
            "Missing required field course_title",
        ),
        (
            None,
            None,
            None,
            False,
            "Missing required field course_title",
        ),
    ],
)
def test_external_course_validate_required_fields(
    external_course_data, title, course_code, course_run_code, is_valid, msg
):
    """
    Tests that ExternalCourse.validate_required_fields validates required fields.
    """
    keymap = get_keymap(external_course_data["course_run_code"])
    external_course = ExternalCourse(external_course_data, keymap=keymap)
    external_course.course_title = title.strip() if title else title
    external_course.course_code = course_code
    external_course.course_run_code = course_run_code
    valid_required_fields, required_fields_msg = (
        external_course.validate_required_fields(keymap=keymap)
    )
    assert valid_required_fields == is_valid
    assert required_fields_msg == msg


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("list_currency", "is_valid", "msg"),
    [
        ("USD", True, None),
        ("INR", False, "Invalid currency: INR."),
        ("EUR", False, "Invalid currency: EUR."),
        ("GBP", False, "Invalid currency: GBP."),
        ("PKR", False, "Invalid currency: PKR."),
    ],
)
def test_external_course_validate_list_currency(
    external_course_data, list_currency, is_valid, msg
):
    """
    Tests that the `USD` is the only valid currency for the External courses.
    """
    keymap = get_keymap(external_course_data["course_run_code"])
    external_course = ExternalCourse(external_course_data, keymap=keymap)
    external_course.list_currency = list_currency
    valid_currency, currency_msg = external_course.validate_list_currency()
    assert valid_currency == is_valid
    assert currency_msg == msg


@pytest.mark.parametrize(
    (
        "external_course_run_id",
        "api_course_run_codes",
        "is_unexpired",
        "expected_is_live",
    ),
    [
        (
            "MO-DBIP.ELE-99-09#1",
            ["MO-DBIP.ELE-99-09#1"],
            True,
            True,
        ),
        (
            "MO-DBIP.ELE-99-09#1",
            ["MO-DBIP.ELE-99-09#2"],
            True,
            False,
        ),
        (
            "MO-DBIP.ELE-99-09#1",
            ["MO-DBIP.ELE-99-09#2"],
            False,
            True,
        ),
    ],
)
@pytest.mark.django_db
def test_deactivate_missing_course_runs(
    mocker,
    external_course_run_id,
    api_course_run_codes,
    is_unexpired,
    expected_is_live,
):
    """
    Tests that `deactivate_missing_course_runs` deactivates the missing API course runs.
    """
    platform = PlatformFactory.create(name=EMERITUS_PLATFORM_NAME)
    course = CourseFactory.create(platform=platform, is_external=True, page=None)
    course_run = CourseRunFactory.create(
        course=course,
        live=True,
        external_course_run_id=external_course_run_id,
    )
    product = ProductFactory.create(content_object=course_run)
    mocker.patch.object(
        course_run.__class__,
        "is_unexpired",
        new_callable=mocker.PropertyMock,
        return_value=is_unexpired,
    )
    mock_now = now_in_utc()
    mocker.patch(
        "courses.sync_external_courses.external_course_sync_api.now_in_utc",
        return_value=mock_now,
    )
    deactivated_runs_list = deactivate_missing_course_runs(
        api_course_run_codes, platform
    )
    course_run.refresh_from_db()
    product.refresh_from_db()
    assert (external_course_run_id in deactivated_runs_list) == (not expected_is_live)
    assert course_run.live == expected_is_live
    assert product.is_active == expected_is_live
    assert (course_run.updated_on == mock_now) == (not expected_is_live)
    assert (product.updated_on == mock_now) == (not expected_is_live)


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.django_db
def test_create_or_update_external_course_page_keeps_duration_without_api_weeks(
    external_course_data,
):
    """
    Test that `create_or_update_external_course_page` keeps the page duration and weeks
    when the API sends no length.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    course_index_page = CourseIndexPageFactory.create(parent=home_page, title="Courses")
    course = CourseFactory.create(is_external=True, page=None)
    external_course_page = ExternalCoursePageFactory.create(
        parent=course_index_page,
        course=course,
        duration="12 Weeks",
        min_weeks=12,
        max_weeks=12,
    )
    external_course_page.save_revision().publish()
    external_course_data["total_weeks"] = 0
    keymap = get_keymap(external_course_data["course_run_code"])

    external_course_page, *_ = create_or_update_external_course_page(
        course_index_page,
        course,
        ExternalCourse(external_course_data, keymap=keymap),
        keymap=keymap,
    )

    latest_revision = external_course_page.get_latest_revision_as_object()
    assert latest_revision.duration == "12 Weeks"
    assert latest_revision.min_weeks == 12
    assert latest_revision.max_weeks == 12


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}, {"platform": GLOBAL_ALUMNI_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.parametrize(
    ("has_existing_values", "expected_fields_overridden"),
    [
        (True, False),  # Existing description and images should not be overridden
        (False, True),  # Empty description and images should be populated
    ],
)
@pytest.mark.django_db
def test_create_or_update_external_course_page_field_override(
    external_course_data,
    has_existing_values,
    expected_fields_overridden,
):
    """
    Test that `create_or_update_external_course_page` only updates empty fields,
    except for marketing URL, duration and weeks, which always follow the API.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    course_index_page = CourseIndexPageFactory.create(parent=home_page, title="Courses")
    course = CourseFactory.create(is_external=True, page=None)

    # Create image for API data
    ImageFactory.create(title=external_course_data["image_name"])

    # Set up existing values or empty values based on test parameter
    if has_existing_values:
        existing_duration = "12 Weeks"
        existing_description = "Existing description that should not be overridden"
        existing_min_weeks = 12
        existing_max_weeks = 12
        existing_image = ImageFactory.create(title="existing_image.jpg")
    else:
        existing_duration = ""
        existing_description = ""
        existing_min_weeks = None
        existing_max_weeks = None
        existing_image = None

    external_course_page = ExternalCoursePageFactory.create(
        parent=course_index_page,
        course=course,
        title=external_course_data["program_name"],
        external_marketing_url="https://old-url.com",
        duration=existing_duration,
        min_weeks=existing_min_weeks,
        max_weeks=existing_max_weeks,
        description=existing_description,
        background_image=existing_image,
        thumbnail_image=existing_image,
    )
    external_course_page.save_revision().publish()

    keymap = get_keymap(external_course_data["course_run_code"])

    (
        external_course_page,
        course_page_created,
        course_page_updated,
        course_page_published,
    ) = create_or_update_external_course_page(
        course_index_page,
        course,
        ExternalCourse(external_course_data, keymap=keymap),
        keymap=keymap,
    )

    latest_revision = external_course_page.get_latest_revision_as_object()

    # Marketing URL, duration and weeks should always be updated
    assert latest_revision.external_marketing_url == clean_url(
        external_course_data["landing_page_url"]
    )
    assert latest_revision.duration == f"{external_course_data['total_weeks']} Weeks"
    assert latest_revision.min_weeks == external_course_data["total_weeks"]
    assert latest_revision.max_weeks == external_course_data["total_weeks"]
    assert course_page_updated is True
    assert course_page_created is False
    # The page has no unpublished changes here, so the update is published.
    assert course_page_published is True

    # Check if fields were overridden based on whether they had existing values
    if expected_fields_overridden:
        # Empty fields should be updated with API data
        assert latest_revision.description == external_course_data["description"]
        assert (
            latest_revision.background_image.title == external_course_data["image_name"]
        )
        assert (
            latest_revision.thumbnail_image.title == external_course_data["image_name"]
        )
    else:
        # Existing values should remain unchanged
        assert latest_revision.description == existing_description
        assert latest_revision.background_image == existing_image
        assert latest_revision.thumbnail_image == existing_image


@pytest.mark.parametrize(
    "external_course_data",
    [{"platform": EMERITUS_PLATFORM_NAME}],
    indirect=True,
)
@pytest.mark.django_db
def test_create_or_update_external_course_page_kept_as_draft(external_course_data):
    """
    Test that when a course page already has unpublished (manual) changes, an API
    update is saved as a draft and NOT published, and `is_published` is returned as False.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    course_index_page = CourseIndexPageFactory.create(parent=home_page, title="Courses")
    course = CourseFactory.create(is_external=True, page=None)
    ImageFactory.create(title=external_course_data["image_name"])

    external_course_page = ExternalCoursePageFactory.create(
        parent=course_index_page,
        course=course,
        title=external_course_data["program_name"],
        external_marketing_url="https://old-url.com",
    )
    # Publish a baseline revision, then leave an unpublished (draft) manual change on top.
    external_course_page.save_revision().publish()
    external_course_page.refresh_from_db()
    external_course_page.title = "Manually edited title"
    external_course_page.save_revision()  # draft, not published
    external_course_page.refresh_from_db()
    assert external_course_page.has_unpublished_changes

    keymap = get_keymap(external_course_data["course_run_code"])

    _, course_page_created, course_page_updated, course_page_published = (
        create_or_update_external_course_page(
            course_index_page,
            course,
            ExternalCourse(external_course_data, keymap=keymap),
            keymap=keymap,
        )
    )

    assert course_page_created is False
    assert course_page_updated is True
    # The page had unpublished changes, so the API update is kept as a draft.
    assert course_page_published is False

    external_course_page.refresh_from_db()
    # The live (published) version still has the old marketing URL.
    assert external_course_page.external_marketing_url == "https://old-url.com"
    assert external_course_page.has_unpublished_changes


def _external_course_row(course_code, course_run_code):
    """An external course JSON row with future dates and the given codes."""
    with Path(
        "courses/sync_external_courses/test_data/batch_test.json"
    ).open() as test_data_file:
        row = json.load(test_data_file)["rows"][0]

    return {
        **row,
        "course_code": course_code,
        "course_run_code": course_run_code,
        "start_date": "2099-09-30",
        "end_date": "2099-11-30",
    }


def test_external_course_readable_id_is_vendor_scoped():
    """
    The same course tag from two vendors must produce two distinct readable IDs.

    `Course.readable_id` is unique across all courses, so dropping the vendor prefix
    made the second vendor's course impossible to create.
    """
    emeritus_course = ExternalCourse(
        _external_course_row("MO-DBIP", "MO-DBIP-99-09#1"), EmeritusKeyMap()
    )
    global_alumni_course = ExternalCourse(
        _external_course_row("MXP-DBIP", "MXP-DBIP-99-09#1"), GlobalAlumniKeyMap()
    )

    assert emeritus_course.course_readable_id == "course-v1:xPRO+MO_DBIP"
    assert global_alumni_course.course_readable_id == "course-v1:xPRO+MXP_DBIP"


def test_external_course_readable_id_keeps_full_course_tag():
    """Course tags containing `.` or `-` are preserved (as `_`), never truncated."""
    external_course = ExternalCourse(
        _external_course_row("MO-MTE.SEPO", "MO-MTE.SEPO-99-09#1"), EmeritusKeyMap()
    )
    assert external_course.course_readable_id == "course-v1:xPRO+MO_MTE_SEPO"


@pytest.mark.parametrize("reverse_feed", [False, True])
@pytest.mark.django_db
def test_update_external_course_runs_uses_earliest_run_weeks(reverse_feed):
    """
    Runs of one course with different lengths give the page the length of the earliest
    run the sync keeps, whatever the feed order, and syncing again adds no page revision.
    Expired runs, runs skipped for bad data and runs without a length are ignored.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")
    later_run = {
        **_external_course_row("MO-AICY", "MO-AICY-99-11#1"),
        "start_date": "2099-11-30",
        "end_date": "2099-12-30",
        "total_weeks": 6,
    }
    earliest_run = {
        **_external_course_row("MO-AICY", "MO-AICY-99-09#1"),
        "total_weeks": 5,
    }
    expired_run = {
        **_external_course_row("MO-AICY", "MO-AICY-20-01#1"),
        "start_date": "2020-01-01",
        "end_date": "2020-02-01",
        "total_weeks": 4,
    }
    skipped_run = {
        **_external_course_row("MO-AICY", "MO-AICY-99-07#1"),
        "start_date": "2099-07-30",
        "list_currency": "EUR",
        "total_weeks": 3,
    }
    no_length_run = {
        **_external_course_row("MO-AICY", "MO-AICY-99-08#1"),
        "start_date": "2099-08-30",
        "total_weeks": 0,
    }
    same_start_run = {
        **_external_course_row("MO-AICY", "MO-AICY-99-09#2"),
        "total_weeks": 7,
    }
    feed = [
        expired_run,
        skipped_run,
        no_length_run,
        earliest_run,
        same_start_run,
        later_run,
    ]
    if reverse_feed:
        feed.reverse()

    update_external_course_runs(feed, keymap=EmeritusKeyMap())
    course_page = Course.objects.get(external_course_id="MO-AICY").page
    revision_count = course_page.revisions.count()
    stats = update_external_course_runs(
        feed, keymap=EmeritusKeyMap()
    ).get_unformatted_stats()

    latest_revision = course_page.get_latest_revision_as_object()
    assert latest_revision.duration == "5 Weeks"
    assert latest_revision.min_weeks == 5
    assert latest_revision.max_weeks == 5
    assert course_page.revisions.count() == revision_count
    assert not stats["course_pages_updated"]


@pytest.mark.django_db
def test_update_external_course_runs_syncs_same_tag_from_two_vendors():
    """
    A course tag already used by another vendor syncs into its own course.

    Regression test for the `courses_course_readable_id_23dff66f_uniq` IntegrityError.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")

    global_alumni_platform = PlatformFactory.create(name=GLOBAL_ALUMNI_PLATFORM_NAME)
    # Courses synced before the vendor prefix was added keep their original readable_id,
    # so this is the shape the colliding course actually has in the database.
    CourseFactory.create(
        title="Materials Characterization and Process Optimization",
        readable_id="course-v1:xPRO+MCPO",
        platform=global_alumni_platform,
        external_course_id="MXP-MCPO",
        page=None,
        is_external=True,
    )

    stats_collector = update_external_course_runs(
        [_external_course_row("MO-MCPO", "MO-MCPO-99-09#1")], keymap=EmeritusKeyMap()
    )
    stats = stats_collector.get_unformatted_stats()

    assert len(stats["courses_created"]) == 1

    emeritus_course = Course.objects.get(external_course_id="MO-MCPO")
    assert emeritus_course.readable_id == "course-v1:xPRO+MO_MCPO"
    assert emeritus_course.platform.name == EMERITUS_PLATFORM_NAME
    assert (
        Course.objects.filter(readable_id__endswith="MCPO", is_external=True).count()
        == 2
    )


@pytest.mark.django_db
def test_update_external_course_runs_reports_integrity_error_and_continues():
    """
    A course that violates a unique constraint is reported, not raised.

    Without this the exception escapes to `task_sync_external_course_runs`, which
    abandons the platform's remaining courses and never sends the stats email.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")

    # Squat on the readable_id that syncing `MO-DBIP` is going to generate.
    CourseFactory.create(
        title="Squatter",
        readable_id="course-v1:xPRO+MO_DBIP",
        platform=PlatformFactory.create(name="Some Other Platform"),
        external_course_id="OTHER-DBIP",
        page=None,
        is_external=True,
    )

    stats_collector = update_external_course_runs(
        [
            _external_course_row("MO-DBIP", "MO-DBIP-99-09#1"),
            _external_course_row("MO-PCCY", "MO-PCCY-99-09#1"),
        ],
        keymap=EmeritusKeyMap(),
    )
    stats = stats_collector.get_unformatted_stats()

    assert [item.code for item in stats["courses_failed"]] == ["MO-DBIP"]
    assert not Course.objects.filter(external_course_id="MO-DBIP").exists()

    # The rest of the batch still syncs.
    assert [item.code for item in stats["courses_created"]] == ["MO-PCCY"]
    assert Course.objects.filter(external_course_id="MO-PCCY").exists()


def _fail_first_course_after_page_creation(mocker):
    """Make the first course raise an IntegrityError after its page was created."""
    return mocker.patch(
        "courses.sync_external_courses.external_course_sync_api"
        ".create_common_child_pages_for_external_courses",
        side_effect=[IntegrityError("late failure"), None],
    )


@pytest.mark.django_db
def test_update_external_course_runs_recovers_after_rollback_following_page_creation(
    mocker,
):
    """
    A rollback that undoes a course page must not break the courses that follow.

    `course_index_page` is fetched once, before the loop, and `add_child()` bumps its
    in-memory `numchild` while the database copy is updated separately. After a
    rollback the cached value is too high, and treebeard then computes the next
    child's path from `get_last_child()`, which is `None` when the index page has no
    children in the database.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")
    _fail_first_course_after_page_creation(mocker)

    stats_collector = update_external_course_runs(
        [
            _external_course_row("MO-DBIP", "MO-DBIP-99-09#1"),
            _external_course_row("MO-PCCY", "MO-PCCY-99-09#1"),
        ],
        keymap=EmeritusKeyMap(),
    )
    stats = stats_collector.get_unformatted_stats()

    assert [item.code for item in stats["courses_failed"]] == ["MO-DBIP"]
    assert not Course.objects.filter(external_course_id="MO-DBIP").exists()
    assert Course.objects.filter(external_course_id="MO-PCCY").exists()


@pytest.mark.django_db
def test_update_external_course_runs_discards_stats_for_rolled_back_course(mocker):
    """
    Work undone by a rollback must not be reported as created in the sync email.

    Success stats are recorded as each step of a course succeeds, but the whole
    course is rolled back if a later step fails.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")
    _fail_first_course_after_page_creation(mocker)

    stats_collector = update_external_course_runs(
        [
            _external_course_row("MO-DBIP", "MO-DBIP-99-09#1"),
            _external_course_row("MO-PCCY", "MO-PCCY-99-09#1"),
        ],
        keymap=EmeritusKeyMap(),
    )
    stats = stats_collector.get_unformatted_stats()

    assert [item.code for item in stats["courses_failed"]] == ["MO-DBIP"]
    for key in ("courses_created", "course_pages_created"):
        assert [item.code for item in stats[key]] == ["MO-PCCY"], (
            f"{key} still reports the rolled-back course"
        )
    for key in ("course_runs_created", "products_created", "product_versions_created"):
        codes = [item.code for item in stats[key]]
        assert not any("DBIP" in code for code in codes), (
            f"{key} still reports rolled-back work: {codes}"
        )


@pytest.mark.django_db
def test_update_external_course_runs_reports_duplicate_course_and_continues():
    """
    A course code matching more than one existing course is reported, not raised.

    Regression test for `Course.MultipleObjectsReturned` (Sentry XPRO-8FR): nothing
    stops two courses from sharing a platform and `external_course_id`, and the
    exception escaped the per-course failure handling, so every course after the
    duplicated one was skipped.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")

    emeritus_platform = PlatformFactory.create(name=EMERITUS_PLATFORM_NAME)
    for readable_id in ("course-v1:xPRO+MCPO", "course-v1:xPRO+MO_MCPO"):
        CourseFactory.create(
            title="Materials Characterization and Process Optimization",
            readable_id=readable_id,
            platform=emeritus_platform,
            external_course_id="MO-MCPO",
            page=None,
            is_external=True,
        )

    stats_collector = update_external_course_runs(
        [
            _external_course_row("MO-MCPO", "MO-MCPO-99-09#1"),
            _external_course_row("MO-PCCY", "MO-PCCY-99-09#1"),
        ],
        keymap=EmeritusKeyMap(),
    )
    stats = stats_collector.get_unformatted_stats()

    assert [(item.code, item.msg) for item in stats["courses_failed"]] == [
        ("MO-MCPO", "More than one existing Course matches, see the logs for details.")
    ]
    assert Course.objects.filter(external_course_id="MO-MCPO").count() == 2
    assert not CourseRun.objects.filter(
        external_course_run_id="MO-MCPO-99-09#1"
    ).exists()

    # The rest of the batch still syncs.
    assert [item.code for item in stats["courses_created"]] == ["MO-PCCY"]
    assert Course.objects.filter(external_course_id="MO-PCCY").exists()


@pytest.mark.django_db
def test_update_external_course_runs_names_model_matching_multiple_records():
    """
    The failure reason names the model whose lookup matched more than one record.

    Lookups other than the course's can also match several records, e.g. the
    `name__icontains` language lookup, and the sync email shouldn't send operators
    looking for duplicate courses that don't exist.
    """
    home_page = HomePageFactory.create(title="Home Page", subhead="<p>subhead</p>")
    CourseIndexPageFactory.create(parent=home_page, title="Courses")
    CourseLanguage.objects.create(name="Klingon")
    CourseLanguage.objects.create(name="Klingon (Classic)")

    stats_collector = update_external_course_runs(
        [
            {
                **_external_course_row("MO-DBIP", "MO-DBIP-99-09#1"),
                "language": "Klingon",
            },
            {
                **_external_course_row("MO-PCCY", "MO-PCCY-99-09#1"),
                "language": "English",
            },
        ],
        keymap=EmeritusKeyMap(),
    )
    stats = stats_collector.get_unformatted_stats()

    assert [(item.code, item.msg) for item in stats["courses_failed"]] == [
        (
            "MO-DBIP",
            "More than one existing CourseLanguage matches, see the logs for details.",
        )
    ]
    assert not Course.objects.filter(external_course_id="MO-DBIP").exists()
    assert [item.code for item in stats["courses_created"]] == ["MO-PCCY"]
