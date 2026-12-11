"""Behavioural tests for the reminder job Cloud Scheduler calls each day."""

# pylint: disable=redefined-outer-name  # pytest fixtures shadow their own names

import os
from datetime import date, timedelta

import pytest
import resend

from app.config import (
    ROSTER_AVAILABILITY_COLLECTION,
    ROSTER_COURSES_COLLECTION,
    ROSTER_MONTHS_COLLECTION,
    STARS_ORG_UNIT_ID,
)
from app.services import roster_months
from tests.conftest import (
    ADMIN_EMAIL,
    ADMIN_ID,
    ADMIN_NAME,
    HEADERS,
    JOBS_KEY,
    MEMBER_ID,
    MEMBER_NAME,
)

pytestmark = pytest.mark.skipif(
    "FIRESTORE_EMULATOR_HOST" not in os.environ,
    reason="needs the Firestore emulator: gcloud emulators firestore start",
)

MONTH = "2027-03"
DATES = ["2027-03-06", "2027-03-07"]
TODAY = date(2027, 2, 1)
JOBS = {"X-API-Key": JOBS_KEY}


@pytest.fixture
def freeze_in(seed, mocker):
    """Open a month freezing some days after TODAY, the admin answered, the member not.

    Returns:
        A function taking the days left until the freeze.
    """
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY)
    # TBC is an answer, so the admin must never be reminded.
    entry = {
        "status": "TBC",
        "updatedBy": ADMIN_ID,
        "updatedByName": ADMIN_NAME,
        "updatedAt": "2027-01-01T00:00:00+00:00",
    }
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{ADMIN_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": ADMIN_ID,
            "entries": {day: entry for day in DATES},
            "pending": {},
        }
    )

    def _open(days_left: int) -> None:
        seed.collection(ROSTER_MONTHS_COLLECTION).document(
            f"{STARS_ORG_UNIT_ID}:{MONTH}"
        ).set(
            {
                "squadronId": STARS_ORG_UNIT_ID,
                "month": MONTH,
                "dates": DATES,
                "freezeAt": (TODAY + timedelta(days=days_left)).isoformat(),
            }
        )

    return _open


@pytest.fixture
def batch(mocker):
    """Record the Resend batch call instead of sending it."""
    return mocker.patch.object(resend.Batch, "send", return_value={"data": []})


def _run(client) -> dict:
    """Call the job as Cloud Scheduler does.

    Args:
        client: The test client.

    Returns:
        The job's answer.
    """
    response = client.post("/roster/tasks/reminders", headers=JOBS)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_reminder_day_emails_only_people_with_blanks(client, freeze_in, batch):
    """TODAY is a reminder day, and only the member left dates blank."""
    freeze_in(6)

    body = _run(client)

    assert body == {"reminders": [MEMBER_ID], "adminSummaries": []}
    emails, options = batch.call_args.args
    assert [email["to"] for email in emails] == [["arae@example.com"]]
    assert "You have 2 dates" in emails[0]["text"]
    assert "March: Sat 6, Sun 7 Mar. Freezes Sun 7 Feb, in 6 days." in emails[0]["text"]
    assert options == {
        "idempotency_key": f"batch-roster-reminders/{TODAY}/0",
        "batch_validation": "permissive",
    }


def test_no_one_is_reminded_between_reminder_days(client, freeze_in, batch, mocker):
    """The day after a reminder day sends nothing, whatever the freeze date."""
    freeze_in(5)
    mocker.patch.object(roster_months, "uk_today", return_value=TODAY + timedelta(1))

    assert _run(client)["reminders"] == []
    batch.assert_not_called()


def test_freeze_day_emails_the_admins_and_nobody_else(client, freeze_in, batch):
    """On the freeze date the job stops nagging and tells the admins who is missing."""
    freeze_in(0)

    body = _run(client)

    assert body["reminders"] == []
    assert body["adminSummaries"] == [{"title": "March", "personIds": [MEMBER_ID]}]
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert MEMBER_NAME in emails[0]["text"]


def test_a_month_already_frozen_is_left_alone(client, freeze_in, batch):
    """The first run after deploy must not fire for old months."""
    freeze_in(-3)

    body = _run(client)

    assert body["reminders"] == []
    assert body["adminSummaries"] == []
    batch.assert_not_called()


def test_two_open_months_send_one_email_each(client, seed, freeze_in, batch):
    """Several open months must never multiply the emails a person gets."""
    freeze_in(6)
    seed.collection(ROSTER_MONTHS_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:2027-04"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": "2027-04",
            "dates": ["2027-04-03"],
            "freezeAt": (TODAY + timedelta(days=30)).isoformat(),
        }
    )

    body = _run(client)

    assert sorted(body["reminders"]) == sorted([ADMIN_ID, MEMBER_ID])
    emails, _ = batch.call_args.args
    assert sorted(email["to"][0] for email in emails) == sorted(
        [ADMIN_EMAIL, "arae@example.com"]
    )
    member = next(e for e in emails if e["to"] == ["arae@example.com"])
    assert "March: Sat 6, Sun 7 Mar." in member["text"]
    assert "April: Sat 3 Apr." in member["text"]


def test_a_course_freeze_day_emails_the_admins(client, seed, freeze_in, batch):
    """A course gets the same freeze-day summary as a month."""
    freeze_in(-3)
    seed.collection(ROSTER_COURSES_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:spring"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "courseId": "spring",
            "title": "Spring course",
            "dates": ["2027-03-20"],
            "freezeAt": TODAY.isoformat(),
        }
    )

    body = _run(client)

    summary = body["adminSummaries"][0]
    assert summary["title"] == "Spring course"
    assert sorted(summary["personIds"]) == sorted([ADMIN_ID, MEMBER_ID])
    emails, _ = batch.call_args.args
    assert [email["to"] for email in emails] == [[ADMIN_EMAIL]]
    assert "Spring course" in emails[0]["text"]


def test_a_course_skips_dates_its_month_has_frozen(client, seed, freeze_in, batch):
    """A date the month froze needs an admin, so the course must not chase it."""
    freeze_in(-3)
    seed.collection(ROSTER_COURSES_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:spring"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "courseId": "spring",
            "title": "Spring course",
            "dates": [DATES[0], "2027-04-17"],
            "freezeAt": (TODAY + timedelta(days=6)).isoformat(),
        }
    )

    _run(client)

    emails, _ = batch.call_args.args
    member = next(e for e in emails if e["to"] == ["arae@example.com"])
    assert "Spring course: Sat 17 Apr." in member["text"]


def test_a_change_awaiting_an_admin_counts_as_answered(client, seed, freeze_in, batch):
    """Someone who answered after the freeze is waiting on an admin, not blank."""
    freeze_in(0)
    pending = {"changeId": "c1", "toStatus": "TBC"}
    seed.collection(ROSTER_AVAILABILITY_COLLECTION).document(
        f"{STARS_ORG_UNIT_ID}:{MONTH}:{MEMBER_ID}"
    ).set(
        {
            "squadronId": STARS_ORG_UNIT_ID,
            "month": MONTH,
            "personId": MEMBER_ID,
            "entries": {},
            "pending": {day: pending for day in DATES},
        }
    )

    assert _run(client)["adminSummaries"] == []
    batch.assert_not_called()


@pytest.mark.usefixtures("seed")
def test_only_the_jobs_key_can_run_it(client):
    """The dashboard's read key must not reach a background job."""
    response = client.post("/roster/tasks/reminders", headers=HEADERS)

    assert response.status_code == 403
