"""Email service for sending authorisation expiry notifications via Resend.

Provides functions to send notification emails using the Resend API
with HTML and plain text templates.
"""

import html
import itertools
import logging
from collections.abc import Sequence
from datetime import date
from urllib.parse import urljoin

import resend

from app.config import (
    CLOUD_TASKS_TARGET_URL,
    EMAIL_FROM,
    RESEND_API_KEY,
    ROSTER_CODE_TTL_MINUTES,
    ROSTER_URL,
)
from app.models.notifications import NotificationBatch
from app.models.roster import ChangeState, Part, RosterChange, Status

logger = logging.getLogger(__name__)

resend.api_key = RESEND_API_KEY


class EmailServiceError(Exception):
    """Exception raised for email service errors."""


def build_unsubscribe_url(batch_id: str) -> str:
    """Build the unsubscribe URL for a notification batch.

    Args:
        batch_id: Notification batch ID, used as the unguessable token.

    Returns:
        Absolute URL to the unsubscribe endpoint.
    """
    # Cloud Tasks calls this same service, so its target URL gives us our own base.
    return urljoin(CLOUD_TASKS_TARGET_URL, f"/unsubscribe/{batch_id}")


def render_email_template(
    batch: NotificationBatch, unsubscribe_url: str | None = None
) -> tuple[str, str]:
    """Generate HTML and plain text email content from notification batch.

    Args:
        batch: NotificationBatch with authorisations to include.
        unsubscribe_url: Link to include in the footer, if available.

    Returns:
        Tuple of (html_content, plain_text_content).
    """
    # Sort auths by expiry date (earliest first)
    sorted_auths = sorted(batch.auths, key=lambda a: a.expiry_date)
    earliest_expiry = sorted_auths[0].expiry_date if sorted_auths else None

    # Plain text version
    plain_lines = [
        f"Dear {batch.resource_name},",
        "",
        (
            f"This is a notification that you have {len(batch.auths)} "
            "STARS authorisation(s) expiring soon."
        ),
        "",
    ]

    if earliest_expiry:
        plain_lines.append(f"Earliest expiry: {earliest_expiry.strftime('%d %B %Y')}")
        plain_lines.append("")

    plain_lines.append("Authorisations expiring:")
    plain_lines.append("-" * 60)

    for auth in sorted_auths:
        expiry_str = auth.expiry_date.strftime("%d %B %Y")
        plain_lines.append(f"- {auth.auth_name}")
        plain_lines.append(f"  Expiry: {expiry_str}")
        plain_lines.append("")

    plain_lines.extend(
        [
            "-" * 60,
            "",
            "Please renew your authorisations via your QESO.",
            "",
            "This is an automated notification from the 661 VGS STARS system.",
        ]
    )

    if unsubscribe_url:
        plain_lines.append(f"Unsubscribe: {unsubscribe_url}")

    plain_lines.extend(["", "https://github.com/mjennings061/vgs-stars"])

    plain_text = "\n".join(plain_lines)

    # HTML version. Names come from STARS, so escape them.
    html_lines = [
        "<html>",
        "<head>",
        "<style>",
        "body { font-family: Arial, sans-serif; line-height: 1.6; color: #333; }",
        "h2 { color: #2c3e50; }",
        "table { border-collapse: collapse; width: 100%; margin: 20px 0; }",
        "th, td { border: 1px solid #ddd; padding: 12px; text-align: left; }",
        "th { background-color: #3498db; color: white; }",
        "tr:nth-child(even) { background-color: #f2f2f2; }",
        ".warning { color: #e74c3c; font-weight: bold; }",
        ".footer { margin-top: 30px; font-size: 0.9em; color: #7f8c8d; }",
        "</style>",
        "</head>",
        "<body>",
        f"<h2>Dear {html.escape(batch.resource_name)},</h2>",
        (
            f"<p>This is a notification that you have <strong>{len(batch.auths)}"
            "</strong> STARS authorisation(s) expiring soon.</p>"
        ),
    ]

    if earliest_expiry:
        html_lines.append(
            (
                f'<p class="warning">Earliest expiry: '
                f'{earliest_expiry.strftime("%d %B %Y")}</p>'
            )
        )

    html_lines.extend(
        [
            "<h3>Authorisations Expiring:</h3>",
            "<table>",
            "<tr>",
            "<th>Authorisation</th>",
            "<th>Expiry Date</th>",
            "</tr>",
        ]
    )

    for auth in sorted_auths:
        expiry_str = auth.expiry_date.strftime("%d %B %Y")
        html_lines.append("<tr>")
        html_lines.append(f"<td>{html.escape(auth.auth_name)}</td>")
        html_lines.append(f"<td>{expiry_str}</td>")
        html_lines.append("</tr>")

    footer_parts = [
        '<p class="footer">This is an automated notification from the ',
        '<a href="https://github.com/mjennings061/vgs-stars">',
        "661 VGS STARS system</a>.",
    ]
    if unsubscribe_url:
        footer_parts.append(
            f'<br><a href="{html.escape(unsubscribe_url)}">Unsubscribe</a>'
        )
    footer_parts.append("</p>")

    html_lines.extend(
        [
            "</table>",
            "<p>Please renew your authorisations via your QESO.</p>",
            "".join(footer_parts),
            "</body>",
            "</html>",
        ]
    )

    html_content = "\n".join(html_lines)

    return html_content, plain_text


def send_notification_email(
    batch: NotificationBatch, batch_id: str | None = None
) -> bool:
    """Send batched notification email via Resend.

    Args:
        batch: NotificationBatch with user and authorisation details.
        batch_id: Persisted batch ID. Enables the unsubscribe link and
            de-duplicates Cloud Tasks retries.

    Returns:
        True if email sent successfully.

    Raises:
        EmailServiceError: If email sending fails.
    """
    logger.info(
        "Sending notification email to %s for %d auths",
        batch.user_email,
        len(batch.auths),
    )

    # Rendered outside the try so a template bug is not reported as a send failure.
    unsubscribe_url = build_unsubscribe_url(batch_id) if batch_id else None
    html_content, plain_text = render_email_template(batch, unsubscribe_url)

    params: resend.Emails.SendParams = {
        "from": EMAIL_FROM,
        "to": [batch.user_email],
        "subject": batch.subject,
        "html": html_content,
        "text": plain_text,
    }

    if unsubscribe_url:
        # RFC 8058 one-click. POST is the endpoint that actually unsubscribes.
        params["headers"] = {
            "List-Unsubscribe": f"<{unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }

    # Idempotency key stops Cloud Tasks retries sending the email twice.
    options: resend.Emails.SendOptions = (
        {"idempotency_key": f"auth-expiry/{batch_id}"} if batch_id else {}
    )

    try:
        email = resend.Emails.send(params, options)
    except Exception as e:
        logger.error("Error sending email to %s: %s", batch.user_email, e)
        raise EmailServiceError(f"Failed to send email: {e}") from e

    logger.info("Email sent to %s (id: %s)", batch.user_email, email.get("id"))
    return True


def send_signin_code_email(email_address: str, name: str, code: str, key: str) -> bool:
    """Send a roster sign-in code via Resend.

    Args:
        email_address: Where to send the code.
        name: Name of the person signing in.
        code: The six-digit code.
        key: Hashed nonce, which de-duplicates Cloud Tasks retries.

    Returns:
        True if the email was sent successfully.

    Raises:
        EmailServiceError: If email sending fails.
    """
    logger.info("Sending roster sign-in code to %s", email_address)

    safe_name = html.escape(name)
    plain_text = (
        f"Hello {name},\n\n"
        f"Your roster sign-in code is {code}.\n\n"
        f"It expires in {ROSTER_CODE_TTL_MINUTES} minutes and can only be used "
        "once. If you did not ask to sign in, you can ignore this email.\n"
    )
    html_content = (
        f"<p>Hello {safe_name},</p>"
        f"<p>Your roster sign-in code is "
        f'<strong style="font-size:1.5em;letter-spacing:0.15em">{code}</strong></p>'
        f"<p>It expires in {ROSTER_CODE_TTL_MINUTES} minutes and can only be used "
        "once. If you did not ask to sign in, you can ignore this email.</p>"
    )

    params: resend.Emails.SendParams = {
        "from": EMAIL_FROM,
        "to": [email_address],
        "subject": f"Your roster sign-in code is {code}",
        "html": html_content,
        "text": plain_text,
    }

    # Idempotency key stops Cloud Tasks retries sending the code twice.
    options: resend.Emails.SendOptions = {"idempotency_key": f"signin-code/{key}"}

    try:
        sent = resend.Emails.send(params, options)
    except Exception as e:
        logger.error("Error sending sign-in code to %s: %s", email_address, e)
        raise EmailServiceError(f"Failed to send sign-in code: {e}") from e

    logger.info("Sign-in code sent to %s (id: %s)", email_address, sent.get("id"))
    return True


def _roster_email(
    to: str, subject: str, paragraphs: list[str]
) -> resend.Emails.SendParams:
    """Build a plain roster email that ends with a link to the roster.

    Args:
        to: Recipient address.
        subject: Subject line.
        paragraphs: Body text, escaped here for the HTML part.

    Returns:
        Resend send parameters.
    """
    paragraphs = [*paragraphs, f"Open the roster: {ROSTER_URL}"]
    return {
        "from": EMAIL_FROM,
        "to": [to],
        "subject": subject,
        "html": "".join(f"<p>{html.escape(p)}</p>" for p in paragraphs),
        "text": "\n\n".join(paragraphs),
    }


def roster_reminder_email(
    to: str, name: str, gaps: Sequence[tuple[str, int, date]]
) -> resend.Emails.SendParams:
    """Build the reminder for someone with dates still blank.

    Args:
        to: Their address.
        name: Their name.
        gaps: Each month or course title, its blank dates and when it freezes.

    Returns:
        Resend send parameters.
    """
    return _roster_email(
        to,
        "VGS Roster: Your dates are required",
        [
            f"Hello {name},",
            "These rosters have dates with no answer. "
            "Please fill them in before each one freezes:",
            *(
                f"{title}: {blanks} date{'s' if blanks != 1 else ''}, "
                f"freezes {freeze_at:%d %b}"
                for title, blanks, freeze_at in gaps
            ),
        ],
    )


def roster_missing_email(
    to: str, title: str, names: list[str]
) -> resend.Emails.SendParams:
    """Build the freeze-day email telling an admin who never answered.

    Args:
        to: The admin's address.
        title: The month or course that froze.
        names: Everyone still with a blank date.

    Returns:
        Resend send parameters.
    """
    # The title stays out of the subject, so admin-typed text never reaches a header.
    return _roster_email(
        to,
        "VGS Roster: A roster has frozen with gaps",
        [
            f"The {title} roster froze today. These people left dates blank:",
            ", ".join(names),
        ],
    )


def _answer(status: Status | None, part: Part | None) -> str:
    """Write an answer the way the grid shows it, such as "Y AM".

    Args:
        status: The answer.
        part: Its half of the day, if any.

    Returns:
        The answer as text.
    """
    return " ".join(value.value for value in (status, part) if value)


def roster_changes_email(
    to: str, changes: list[RosterChange]
) -> resend.Emails.SendParams:
    """Build the email telling an admin which changes are waiting for approval.

    Args:
        to: The admin's address.
        changes: The changes waiting, newest first.

    Returns:
        Resend send parameters.
    """
    # The reason is typed by a member, so it stays out of the subject.
    return _roster_email(
        to,
        "VGS Roster: Changes waiting for approval",
        [
            "These changes after the freeze are waiting for an admin:",
            *(
                f"{c.updated_by_name}, {c.date:%a %d %b}: "
                f"{_answer(c.from_status, c.from_part)} to "
                f"{_answer(c.to_status, c.to_part)}. Reason: {c.reason}"
                for c in changes
            ),
        ],
    )


def roster_user_changes_email(
    to: str, name: str, changes: list[RosterChange]
) -> resend.Emails.SendParams:
    """Build the email telling a user what admins changed or decided on their answers.

    Args:
        to: The user's address.
        name: The user's name.
        changes: Admin edits and decisions on their answers, newest first.

    Returns:
        Resend send parameters.
    """
    lines = [f"Hello {name},", "An admin has updated your roster answers:"]
    for c in changes:
        answer = (
            f"{_answer(c.from_status, c.from_part) or 'blank'} to "
            f"{_answer(c.to_status, c.to_part)}"
        )
        if c.state == ChangeState.REJECTED:
            line = (
                f"{c.decided_by_name} turned down your change from {answer}. "
                f"Reason: {c.decision_comment}"
            )
        elif c.decided_by_name:
            line = f"{c.decided_by_name} approved your change from {answer}."
        else:
            line = f"{c.updated_by_name} changed your answer from {answer}."
        lines.append(f"{c.date:%a %d %b}: {line}")
    # The subject is fixed so text an admin typed cannot alter the email's headers.
    return _roster_email(to, "VGS Roster: Your answers have been updated", lines)


def roster_week_changes_email(
    to: str, changes: list[RosterChange], names: dict[str, str]
) -> resend.Emails.SendParams:
    """Build the email telling DS/DE which answers for this week have changed.

    Args:
        to: Their address.
        changes: Requests and changes to dates between today and Sunday, newest first.
        names: Each person's name by person id.

    Returns:
        Resend send parameters.
    """
    lines = ["These roster answers for this week have changed:"]
    for c in changes:
        # A request approved before this email went out still shows as a request.
        direct = c.state == ChangeState.APPROVED and not c.decided_by_name
        lines.append(
            f"{names.get(c.person_id, c.person_id)}, {c.date:%a %d %b}: "
            f"{_answer(c.from_status, c.from_part) or 'blank'} to "
            f"{_answer(c.to_status, c.to_part)}, "
            f"{'changed' if direct else 'requested'} by {c.updated_by_name}."
        )
    return _roster_email(to, "VGS Roster: This week's answers have changed", lines)


def send_batch(emails: list[resend.Emails.SendParams], idempotency_key: str) -> list:
    """Send emails in Resend batches of 100, its limit per call.

    Args:
        emails: The emails to send.
        idempotency_key: Stops a rerun with the same emails sending them twice.

    Returns:
        Resend's per-email validation errors, each with the index it refers to.

    Raises:
        EmailServiceError: If a call fails.
    """
    errors = []
    for i, chunk in enumerate(itertools.batched(emails, 100)):
        key = f"{idempotency_key}/{i}"
        # Permissive, so one bad address from STARS does not stop everyone else's.
        options: resend.Batch.SendOptions = {
            "idempotency_key": key,
            "batch_validation": "permissive",
        }
        try:
            sent = resend.Batch.send(list(chunk), options)
        except Exception as e:
            # A rerun with changed data cannot resend, so this slice already went.
            if getattr(e, "error_type", None) == "invalid_idempotent_request":
                logger.warning("Email batch %s already sent today", key)
                continue
            logger.error("Error sending email batch %s: %s", key, e)
            raise EmailServiceError(f"Failed to send email batch: {e}") from e
        errors += [
            {**error, "index": error["index"] + i * 100}
            for error in sent.get("errors") or []
        ]
        logger.info("Sent email batch %s of %d", key, len(chunk))
    return errors
