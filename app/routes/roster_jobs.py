"""Roster jobs that Cloud Scheduler and Cloud Tasks call with the jobs key."""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.config import SCOPE_ROSTER_JOBS
from app.models.roster import ChangeState, Role
from app.security import require_scope
from app.services import (
    email_service,
    roster_auth,
    roster_availability,
    roster_months,
    roster_reminders,
)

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


class AdminSummaryResponse(BaseModel):
    """A month or course freezing today, and who still has blank dates on it."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, from_attributes=True
    )

    title: str
    person_ids: list[str]


class RemindersResponse(BaseModel):
    """What the reminder job sent today."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    reminders: list[str]
    admin_summaries: list[AdminSummaryResponse]


class SendChangesRequest(BaseModel):
    """Body naming the change whose quiet period has ended."""

    change_id: str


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
        email_service.roster_reminder_email(r.email, r.name, r.gaps) for r in reminders
    ]
    recipients = [r.person_id for r in reminders]
    for summary in summaries:
        for address in summary.admin_emails:
            emails.append(
                email_service.roster_missing_email(
                    address, summary.title, summary.names
                )
            )
            recipients.append(f"admin summary {summary.title}")

    errors = []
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

    logger.info("Sent %d of %d emails", len(emails) - len(errors), len(emails))
    return RemindersResponse(
        reminders=[r.person_id for r in reminders],
        admin_summaries=[AdminSummaryResponse.model_validate(s) for s in summaries],
    )


@router.post("/send-changes", status_code=status.HTTP_204_NO_CONTENT)
async def send_changes(request: SendChangesRequest) -> None:
    """Email the admins every change awaiting approval, once changes go quiet.

    Args:
        request: The change whose quiet period has ended.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    changes = await roster_availability.list_changes(notified=False)
    # Newest first; a newer change has its own task coming, which sends the lot.
    if not changes or changes[0][0] != request.change_id:
        return

    # A change decided during the quiet period is left out but still marked.
    waiting = [change for _, change in changes if change.state == ChangeState.PENDING]
    if waiting:
        emails = [
            email_service.roster_changes_email(person.email, waiting)
            for person in await roster_auth.list_people()
            if person.role == Role.ADMIN and person.email
        ]
        if not emails:
            # Left unmarked, so the next change's email still lists them.
            logger.error("No admin email for the roster changes email")
            return
        try:
            # A thread, so a slow Resend does not stall every other request.
            errors = await asyncio.to_thread(
                email_service.send_batch,
                emails,
                f"batch-roster-changes/{request.change_id}",
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Change emails failed",
            ) from e
        for error in errors:
            logger.error("Change email not sent to an admin: %s", error["message"])

    await roster_availability.mark_notified([change_id for change_id, _ in changes])
    logger.info("Admins emailed about %d changes", len(waiting))


@router.post("/send-user-changes", status_code=status.HTTP_204_NO_CONTENT)
async def send_user_changes(request: SendChangesRequest) -> None:
    """Email a user once about recent admin edits and decisions on their answers.

    Args:
        request: The change that started this email.

    Raises:
        HTTPException: 502 if Resend fails, so Cloud Tasks retries.
    """
    changes = await roster_availability.list_changes(user_notified=False)
    person_id = next((c.person_id for i, c in changes if i == request.change_id), None)
    theirs = [(i, c) for i, c in changes if c.person_id == person_id]
    # Only the user's latest change sends, so several changes arrive as one email.
    if not theirs or theirs[0][0] != request.change_id:
        return

    person = await roster_auth.get_person(person_id)
    if person is None or not person.email:
        # No address to send to, so mark them done rather than keep trying.
        logger.info("Change email due but no email: person %s", person_id)
    else:
        email = email_service.roster_user_changes_email(
            person.email, person.name, [c for _, c in theirs]
        )
        try:
            # Run in the background so slow email does not hold up other requests.
            errors = await asyncio.to_thread(
                email_service.send_batch,
                [email],
                # Including the count means a retry with a new change still sends.
                f"batch-roster-user-changes/{request.change_id}/{len(theirs)}",
            )
        except email_service.EmailServiceError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="User change email failed",
            ) from e
        for error in errors:
            logger.error(
                "Change email not sent to person %s: %s", person_id, error["message"]
            )
        if not errors:
            logger.info("Person %s emailed about %d changes", person_id, len(theirs))

    await roster_availability.mark_notified([i for i, _ in theirs], "userNotified")
