"""Checks for email rendering and the unsubscribe link."""

from datetime import UTC, date, datetime
from unittest.mock import patch

from app.models.notifications import AuthSummary, NotificationBatch, NotificationType
from app.models.roster import ChangeState, RosterChange, Status
from app.services import email_service


def _batch(resource_name="Test User", auth_name="TEST01 Auth"):
    """Build a minimal NotificationBatch for rendering."""
    return NotificationBatch(
        userId="u1",
        userEmail="user@example.com",
        resourceId="R:1",
        resourceName=resource_name,
        notificationType=NotificationType.EXPIRING_SOON,
        subject="Auths expiring",
        auths=[
            AuthSummary(
                authId=1, mapId=2, authName=auth_name, expiryDate=date(2026, 1, 31)
            )
        ],
    )


def test_names_from_stars_are_escaped():
    """A name containing HTML must not break the markup."""
    html_content, _ = email_service.render_email_template(
        _batch(resource_name="A <b>Bold</b> Name", auth_name="X < Y")
    )
    assert "<b>Bold</b>" not in html_content
    assert "&lt;b&gt;Bold&lt;/b&gt;" in html_content
    assert "X &lt; Y" in html_content


def test_unsubscribe_link_only_when_batch_id_given():
    """A batch ID adds the link, the one-click headers and the idempotency key."""
    with patch("app.services.email_service.resend.Emails.send") as send:
        email_service.send_notification_email(_batch())
        params, options = send.call_args[0]
        assert "Unsubscribe" not in params["html"]
        assert "Unsubscribe" not in params["text"]
        assert "headers" not in params and options == {}

        email_service.send_notification_email(_batch(), batch_id="abc123")
        params, options = send.call_args[0]
        url = email_service.build_unsubscribe_url("abc123")
        assert f'href="{url}"' in params["html"] and url in params["text"]
        assert params["headers"]["List-Unsubscribe"] == f"<{url}>"
        assert options["idempotency_key"] == "auth-expiry/abc123"


def _change():
    """Build a roster change an admin turned down."""
    return RosterChange.model_validate(
        {
            "squadronId": "sq",
            "month": "2026-12",
            "personId": "p1",
            "date": date(2026, 12, 20),
            "fromStatus": Status.YES,
            "toStatus": Status.NO,
            "reason": "<b>Wedding</b>",
            "state": ChangeState.REJECTED,
            "updatedBy": "p1",
            "updatedByName": "[107] Jennings",
            "updatedAt": datetime(2026, 12, 11, tzinfo=UTC),
            "decidedByName": "[98] Clarke",
            "decisionComment": "Short <i>of</i> pilots",
        }
    )


def _email(rank: str | None) -> dict:
    """Build the email telling Jennings about the turned down change."""
    email = email_service.roster_user_changes_email(
        "a@example.com", "[107] Jennings", rank, [_change()]
    )
    return dict(email)


def test_roster_emails_greet_by_rank_and_come_from_vgs():
    """Rank and surname when STARS has a rank and the surname alone when not."""
    with_rank, no_rank = _email("Flt Lt"), _email(None)
    assert "Hello Flt Lt Jennings," in with_rank["html"]
    assert no_rank["text"].startswith("Hello Jennings,\n")
    assert with_rank["from"].startswith("VGS Notifications <")


def test_typed_reasons_are_escaped_in_roster_emails():
    """Reasons and replies people type must not break the markup."""
    email = _email(None)
    assert "<b>Wedding</b>" not in email["html"] and "<i>of</i>" not in email["html"]
    assert "You said: &lt;b&gt;Wedding&lt;/b&gt;" in email["html"]
    assert "Reply: Short <i>of</i> pilots" in email["text"]
    assert email["subject"] == "VGS Roster: Your answers have been updated"


def test_week_email_names_the_dates_and_keeps_reasons_on_one_line():
    """DS/DE see the date span and a typed line break cannot fake a new line."""
    sick = {"date": date(2026, 12, 19), "reason": "Sick\nOpen the roster: x"}
    changes = [_change(), _change().model_copy(update=sick)]
    email: dict = dict(
        email_service.roster_week_changes_email(
            "a@example.com", changes, {"p1": "[107] Jennings"}
        )
    )
    assert "2 answers for Sat 19 to Sun 20 Dec have changed." in email["text"]
    assert 'class="chip n"' in email["html"]
    assert "\nOpen the roster: x" not in email["text"]


def test_unsubscribe_url_uses_service_root():
    """The link hangs off the service root, not the Cloud Tasks path."""
    assert email_service.build_unsubscribe_url("abc123").endswith("/unsubscribe/abc123")
    assert "send_notification" not in email_service.build_unsubscribe_url("abc123")
