"""Daily roster jobs that Cloud Scheduler calls with the jobs key."""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.config import SCOPE_ROSTER_JOBS
from app.security import require_scope
from app.services import email_service, roster_auth, roster_months, roster_reminders

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/roster/tasks",
    tags=["roster"],
    dependencies=[Depends(require_scope(SCOPE_ROSTER_JOBS))],
)


class SyncPeopleResponse(BaseModel):
    """What the people sync changed."""

    synced: int
    deactivated: int


class ReminderResponse(BaseModel):
    """One person reminded today."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    person_id: str
    month: str
    blanks: int


class AdminSummaryResponse(BaseModel):
    """A month freezing today, and who still has blank dates on it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    month: str
    person_ids: list[str]


class RemindersResponse(BaseModel):
    """What the reminder job sent today."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    reminders: list[ReminderResponse]
    admin_summaries: list[AdminSummaryResponse]


@router.post("/sync-people", response_model=SyncPeopleResponse)
async def sync_people() -> SyncPeopleResponse:
    """Copy the squadron from STARS into the people cache.

    Returns:
        How many people were synced and newly marked inactive.
    """
    synced, deactivated = await roster_auth.sync_people()
    return SyncPeopleResponse(synced=synced, deactivated=deactivated)


@router.post("/reminders", response_model=RemindersResponse)
async def send_reminders() -> RemindersResponse:
    """Email today's reminders and freeze-day admin summaries in one batch.

    Returns:
        The reminders and admin summaries sent today.

    Raises:
        HTTPException: 502 if Resend fails.
    """
    today = roster_months.uk_today()
    reminders, summaries = await roster_reminders.plan(today)

    emails = [
        email_service.roster_reminder_email(
            r.email, r.name, r.month, r.blanks, r.freeze_at
        )
        for r in reminders
    ]
    recipients = [r.person_id for r in reminders]
    for summary in summaries:
        for address in summary.admin_emails:
            emails.append(
                email_service.roster_missing_email(
                    address, summary.month, summary.names
                )
            )
            recipients.append(f"admin summary {summary.month}")

    if emails:
        try:
            # A thread, so a slow Resend does not stall every other request.
            errors = await asyncio.to_thread(
                email_service.send_batch, emails, f"batch-roster-reminders/{today}"
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Reminder emails failed",
            ) from e
        for error in errors:
            # Logged by person id, never by address.
            logger.error(
                "Reminder not sent to %s: %s",
                recipients[error["index"]],
                error["message"],
            )

    logger.info(
        "Sent %d reminders and %d admin summaries", len(reminders), len(summaries)
    )
    return RemindersResponse(
        reminders=[ReminderResponse.model_validate(r) for r in reminders],
        admin_summaries=[AdminSummaryResponse.model_validate(s) for s in summaries],
    )
