"""
Approval workflow handlers for Slack.

Handles admin approval/rejection of onboarding requests.
"""

import logging
import re
from typing import Optional

from slack_bolt import App
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from ..config import Config, GoogleCalendarConfig
from ..models.onboarding_request import OnboardingRequest, OnboardingStatus
from ..services.github_service import GitHubService
from ..services.calendar_service import CalendarService
from ..services.huggingface_service import (
    ACCESS_LEVELS,
    HuggingFaceService,
    default_access_level,
    validate_username as validate_hf_username,
)
from ..storage import RequestStorage, get_request, get_storage, save_request, delete_request

logger = logging.getLogger(__name__)


def register_approval_handlers(app: App, config: Config):
    """Register all approval-related handlers with the Slack app."""

    github_service = GitHubService(config.github.token, config.github.org_name)

    calendar_service = None
    if config.google_calendar:
        calendar_service = CalendarService(
            config.google_calendar.credentials_file,
            config.google_calendar.calendars,
        )

    hf_service = create_hf_service(config)

    @app.action("approve_onboarding")
    def handle_approve(ack, body, client: WebClient, action):
        """Handle approval of an onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            logger.error(f"No request found for user {user_id}")
            return

        # Get selected teams from the message
        # Parse from the state or use defaults
        selected_team_ids = _get_selected_teams(body)

        request.github_teams = selected_team_ids
        request.hf_access = _get_selected_hf_access(body, request)
        request.approved_by = admin_id
        request.update_status(OnboardingStatus.GITHUB_PENDING)
        save_request(request)

        # Update the approval message
        _update_approval_message(client, body, "Approved", request)

        # Process the approval
        _process_approval(client, config, request, github_service, calendar_service, hf_service)

    @app.action("reject_onboarding")
    def handle_reject(ack, body, client: WebClient, action):
        """Handle rejection of an onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            return

        request.update_status(OnboardingStatus.REJECTED)
        save_request(request)

        # Update the approval message
        _update_approval_message(client, body, "Rejected", request)

        # Notify the user
        try:
            client.chat_postMessage(
                channel=request.slack_channel_id,
                text="Your onboarding request was not approved. Please contact the lab admin for more information.",
            )
        except SlackApiError as e:
            logger.error(f"Error notifying user of rejection: {e}")

        # Clean up
        delete_request(user_id)

    @app.action("request_changes_onboarding")
    def handle_request_changes(ack, body, client: WebClient, action):
        """Handle request for changes to an onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            return

        # Open a modal for the admin to specify what changes are needed
        try:
            client.views_open(
                trigger_id=body["trigger_id"],
                view={
                    "type": "modal",
                    "callback_id": f"request_changes_modal_{user_id}",
                    "private_metadata": user_id,
                    "title": {"type": "plain_text", "text": "Request Changes"},
                    "submit": {"type": "plain_text", "text": "Send"},
                    "close": {"type": "plain_text", "text": "Cancel"},
                    "blocks": [
                        {
                            "type": "input",
                            "block_id": "changes_block",
                            "element": {
                                "type": "plain_text_input",
                                "action_id": "changes_input",
                                "multiline": True,
                                "placeholder": {
                                    "type": "plain_text",
                                    "text": "Describe the changes needed...",
                                },
                            },
                            "label": {
                                "type": "plain_text",
                                "text": "What changes are needed?",
                            },
                        },
                    ],
                },
            )
        except SlackApiError as e:
            logger.error(f"Error opening changes modal: {e}")

    @app.view(re.compile(r"request_changes_modal_.*"))
    def handle_changes_modal(ack, body, client: WebClient, view):
        """Handle submission of the request changes modal."""
        ack()

        user_id = view["private_metadata"]
        request = get_request(user_id)
        if not request:
            return

        changes_text = view["state"]["values"]["changes_block"]["changes_input"]["value"]

        request.update_status(OnboardingStatus.PENDING_INFO)
        save_request(request)

        # Notify the user
        try:
            client.chat_postMessage(
                channel=request.slack_channel_id,
                text="The admin has requested some changes to your onboarding information.",
                blocks=[
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": ":memo: *Changes Requested*\n\nThe lab admin has requested the following changes:",
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f">{changes_text}",
                        },
                    },
                    {
                        "type": "actions",
                        "elements": [
                            {
                                "type": "button",
                                "text": {"type": "plain_text", "text": "Update Information"},
                                "action_id": "open_onboarding_form",
                            },
                        ],
                    },
                ],
            )
        except SlackApiError as e:
            logger.error(f"Error notifying user of changes: {e}")

    @app.action("github_teams_select")
    def handle_teams_select(ack, body):
        """Handle GitHub team selection (just acknowledge, we'll read the value on approval)."""
        ack()

    @app.action("hf_access_select")
    def handle_hf_access_select(ack, body):
        """Handle Hugging Face access selection (just acknowledge, we'll read the value on approval)."""
        ack()

    # ========== Workflow-initiated onboarding approval handlers ==========
    # These handlers are for approving onboarding requests that came through
    # Workflow Builder workflows (member-initiated) rather than slash commands.

    @app.action("approve_workflow_onboarding")
    def handle_workflow_approve(ack, body, client: WebClient, action, complete, fail):
        """Handle approval of a workflow-initiated onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            logger.error(f"No request found for user {user_id}")
            return

        # Get selected teams from the message
        selected_team_ids = _get_selected_teams(body)

        request.github_teams = selected_team_ids
        request.hf_access = _get_selected_hf_access(body, request)
        request.approved_by = admin_id
        request.update_status(OnboardingStatus.GITHUB_PENDING)
        save_request(request)

        # Update the approval message
        _update_approval_message(client, body, "Approved", request)

        # Process the approval
        _process_approval(client, config, request, github_service, calendar_service, hf_service)

        # Complete the workflow step (if it came from a workflow)
        try:
            from .workflow_step import get_workflow_execution, delete_workflow_execution
            execution = get_workflow_execution(user_id)
            if execution and complete:
                complete({
                    "status": "approved",
                    "github_username": request.github_username,
                    "name": request.name,
                })
                delete_workflow_execution(user_id)
        except Exception as e:
            logger.warning(f"Could not complete workflow step: {e}")

    @app.action("reject_workflow_onboarding")
    def handle_workflow_reject(ack, body, client: WebClient, action, complete, fail):
        """Handle rejection of a workflow-initiated onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            return

        request.update_status(OnboardingStatus.REJECTED)
        save_request(request)

        # Update the approval message
        _update_approval_message(client, body, "Rejected", request)

        # Notify the user
        try:
            client.chat_postMessage(
                channel=request.slack_channel_id,
                text="Your onboarding request was not approved. Please contact the lab admin for more information.",
            )
        except SlackApiError as e:
            logger.error(f"Error notifying user of rejection: {e}")

        # Fail the workflow step (if it came from a workflow)
        try:
            from .workflow_step import get_workflow_execution, delete_workflow_execution
            execution = get_workflow_execution(user_id)
            if execution and fail:
                fail("Onboarding request was rejected by admin")
                delete_workflow_execution(user_id)
        except Exception as e:
            logger.warning(f"Could not fail workflow step: {e}")

        # Clean up
        delete_request(user_id)

    @app.action("request_changes_workflow_onboarding")
    def handle_workflow_request_changes(ack, body, client: WebClient, action):
        """Handle request for changes to a workflow-initiated onboarding request."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        request = get_request(user_id)
        if not request:
            return

        # Open a modal for the admin to specify what changes are needed
        try:
            client.views_open(
                trigger_id=body["trigger_id"],
                view={
                    "type": "modal",
                    "callback_id": f"workflow_changes_modal_{user_id}",
                    "private_metadata": user_id,
                    "title": {"type": "plain_text", "text": "Request Changes"},
                    "submit": {"type": "plain_text", "text": "Send"},
                    "close": {"type": "plain_text", "text": "Cancel"},
                    "blocks": [
                        {
                            "type": "input",
                            "block_id": "changes_block",
                            "element": {
                                "type": "plain_text_input",
                                "action_id": "changes_input",
                                "multiline": True,
                                "placeholder": {
                                    "type": "plain_text",
                                    "text": "Describe the changes needed...",
                                },
                            },
                            "label": {
                                "type": "plain_text",
                                "text": "What changes are needed?",
                            },
                        },
                    ],
                },
            )
        except SlackApiError as e:
            logger.error(f"Error opening changes modal: {e}")

    @app.view(re.compile(r"workflow_changes_modal_.*"))
    def handle_workflow_changes_modal(ack, body, client: WebClient, view):
        """Handle submission of the workflow changes request modal."""
        ack()

        user_id = view["private_metadata"]
        request = get_request(user_id)
        if not request:
            return

        changes_text = view["state"]["values"]["changes_block"]["changes_input"]["value"]

        request.update_status(OnboardingStatus.PENDING_INFO)
        save_request(request)

        # Notify the user
        try:
            client.chat_postMessage(
                channel=request.slack_channel_id,
                text="The admin has requested some changes to your onboarding information.",
                blocks=[
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": ":memo: *Changes Requested*\n\nThe lab admin has requested the following changes:",
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": f">{changes_text}",
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "Please reply to this message with the updated information, or re-run the \"Join the lab\" workflow.",
                        },
                    },
                ],
            )
        except SlackApiError as e:
            logger.error(f"Error notifying user of changes: {e}")

    @app.action("start_offboarding_workflow")
    def handle_start_offboarding(ack, body, client: WebClient, action):
        """Handle the start offboarding button from workflow notification."""
        ack()

        user_id = action["value"]
        admin_id = body["user"]["id"]

        # Verify admin
        if admin_id != config.slack.admin_user_id:
            return

        # Open modal to select what to revoke
        try:
            client.views_open(
                trigger_id=body["trigger_id"],
                view={
                    "type": "modal",
                    "callback_id": f"offboarding_modal_{user_id}",
                    "private_metadata": user_id,
                    "title": {"type": "plain_text", "text": "Offboarding"},
                    "submit": {"type": "plain_text", "text": "Process"},
                    "close": {"type": "plain_text", "text": "Cancel"},
                    "blocks": [
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f"Select what access to revoke for <@{user_id}>:",
                            },
                        },
                        {
                            "type": "input",
                            "block_id": "revoke_options",
                            "element": {
                                "type": "checkboxes",
                                "action_id": "revoke_checkboxes",
                                "options": [
                                    {
                                        "text": {"type": "plain_text", "text": "Remove from GitHub org"},
                                        "value": "github",
                                    },
                                    {
                                        "text": {"type": "plain_text", "text": "Remove calendar access"},
                                        "value": "calendar",
                                    },
                                    {
                                        "text": {"type": "plain_text", "text": "Move to alumni on website"},
                                        "value": "website_alumni",
                                    },
                                ],
                                "initial_options": [
                                    {
                                        "text": {"type": "plain_text", "text": "Remove from GitHub org"},
                                        "value": "github",
                                    },
                                    {
                                        "text": {"type": "plain_text", "text": "Remove calendar access"},
                                        "value": "calendar",
                                    },
                                    {
                                        "text": {"type": "plain_text", "text": "Move to alumni on website"},
                                        "value": "website_alumni",
                                    },
                                ],
                            },
                            "label": {"type": "plain_text", "text": "Access to revoke"},
                        },
                    ],
                },
            )
        except SlackApiError as e:
            logger.error(f"Error opening offboarding modal: {e}")


def _get_selected_teams(body: dict) -> list[int]:
    """Extract selected team IDs from the message state."""
    try:
        state = body.get("state", {}).get("values", {})
        for block_id, block_data in state.items():
            if "github_teams_select" in block_data:
                selected = block_data["github_teams_select"].get("selected_options", [])
                return [int(opt["value"]) for opt in selected]
    except (KeyError, ValueError) as e:
        logger.warning(f"Error parsing team selection: {e}")

    return []


HF_ACCESS_BLOCK_ID = "hf_access_block"
HF_ACCESS_ACTION_ID = "hf_access_select"

_HF_ACCESS_OPTIONS = [
    {
        "text": {"type": "plain_text", "text": "Senior"},
        "description": {
            "type": "plain_text",
            "text": "Contributor; write access to shared storage and the backups group",
        },
        "value": "senior",
    },
    {
        "text": {"type": "plain_text", "text": "Member"},
        "description": {
            "type": "plain_text",
            "text": "Read-only access to shared storage; no backups, nothing of their own",
        },
        "value": "member",
    },
    {
        "text": {"type": "plain_text", "text": "Skip"},
        "description": {"type": "plain_text", "text": "Do not add to Hugging Face"},
        "value": "skip",
    },
]


def create_hf_service(config: Config) -> Optional[HuggingFaceService]:
    """Build the Hugging Face service, or None when it is not configured."""
    if not config.huggingface:
        return None
    return HuggingFaceService(
        config.huggingface.token,
        config.huggingface.org_name,
        config.huggingface.shared_group,
        config.huggingface.backup_group,
    )


def build_hf_access_block(request: OnboardingRequest) -> Optional[dict]:
    """
    Build the "Hugging Face access" selector for an approval message.

    Returns None when the request has no Hugging Face username, in which case
    the selector is not shown. The default is "senior" for the senior lab
    roles and "member" for everyone else.
    """
    if not request.huggingface_username:
        return None

    default = request.hf_access or default_access_level(request.role)
    initial = next(
        (o for o in _HF_ACCESS_OPTIONS if o["value"] == default),
        _HF_ACCESS_OPTIONS[1],
    )
    return {
        "type": "section",
        "block_id": HF_ACCESS_BLOCK_ID,
        "text": {
            "type": "mrkdwn",
            "text": f"*Hugging Face access* for `{request.huggingface_username}`:",
        },
        "accessory": {
            "type": "radio_buttons",
            "action_id": HF_ACCESS_ACTION_ID,
            "options": _HF_ACCESS_OPTIONS,
            "initial_option": initial,
        },
    }


def _get_selected_hf_access(body: dict, request: OnboardingRequest) -> str:
    """
    Extract the selected Hugging Face access level from the message state.

    Falls back to the default for the request's role when the message carries
    no selection, and returns "" when the request has no Hugging Face username.
    """
    if not request.huggingface_username:
        return ""

    valid = {opt["value"] for opt in _HF_ACCESS_OPTIONS}
    try:
        state = body.get("state", {}).get("values", {})
        for block_id, block_data in state.items():
            if HF_ACCESS_ACTION_ID in block_data:
                selected = block_data[HF_ACCESS_ACTION_ID].get("selected_option") or {}
                if selected.get("value") in valid:
                    return selected["value"]
    except (KeyError, AttributeError, TypeError) as e:
        logger.warning(f"Error parsing Hugging Face access selection: {e}")

    return default_access_level(request.role)


def warn_if_hf_username_invalid(
    client: WebClient,
    channel: str,
    submitter_id: str,
    username: str,
    thread_ts: Optional[str] = None,
):
    """
    Tell the admin when a Hugging Face username could not be confirmed.

    Used by the workflow paths, where the member cannot be asked to retry.
    The request continues either way; the admin can pick "Skip" on approval.
    """
    if not username:
        return
    is_valid, error_msg = validate_hf_username(username)
    if is_valid:
        return
    try:
        client.chat_postMessage(
            channel=channel,
            text=f":warning: Hugging Face username `{username}` for <@{submitter_id}> "
            f"could not be confirmed: {error_msg}",
            thread_ts=thread_ts,
        )
    except SlackApiError as e:
        logger.error(f"Error sending Hugging Face username warning: {e}")


def finish_pending_seniors(
    storage: RequestStorage,
    hf_service: Optional[HuggingFaceService],
) -> list[str]:
    """
    Finish the Hugging Face upgrade for seniors who have accepted their invitation.

    A senior who was not yet in the organization is first invited by email,
    which only gives them `no_access` plus the shared group. This goes through
    the stored requests still flagged `hf_senior_pending` and raises each
    person who has since accepted to `contributor`, with write access to the
    shared and backup groups. A senior stays flagged while the backup group
    does not exist, and is added to it on the first call after it has been
    created. Called at bot startup and at the start of each approval.
    Failures are logged, never raised.

    Returns:
        Names of the people whose upgrade was finished on this call
    """
    finished: list[str] = []
    if hf_service is None:
        return finished

    try:
        pending = [r for r in storage.get_all().values() if r.hf_senior_pending]
    except Exception as e:
        logger.error(f"Error reading pending Hugging Face upgrades: {e}")
        return finished

    for request in pending:
        # Only the username the approved invitation went to is ever upgraded.
        # huggingface_username can be changed by a resubmitted form, and an
        # upgrade must not follow it to an account nobody approved.
        username = request.hf_pending_username
        if not username:
            logger.warning(
                f"Request for {request.slack_user_id} is flagged for a Hugging Face upgrade "
                "but records no invited username; clearing the flag without upgrading anyone"
            )
            request.hf_senior_pending = False
            try:
                storage.save(request)
            except Exception as e:
                logger.error(f"Error clearing a stale Hugging Face upgrade flag: {e}")
            continue
        try:
            success, error = hf_service.finish_senior(username)
            if success:
                request.hf_senior_pending = False
                request.hf_pending_username = ""
                storage.save(request)
                finished.append(request.name or username)
                logger.info(f"Finished Hugging Face upgrade for {username}")
            elif error == "not a member yet":
                logger.info(f"Hugging Face upgrade for {username} still pending: {error}")
            else:
                logger.warning(f"Hugging Face upgrade for {username} still pending: {error}")
        except Exception as e:
            logger.error(f"Error finishing Hugging Face upgrade for {username}: {e}")

    return finished


def _run_huggingface_step(
    request: OnboardingRequest,
    hf_service: Optional[HuggingFaceService],
    results: list,
    errors: list,
):
    """Give the new member Hugging Face access, adding one line to results or errors."""
    username = request.huggingface_username

    if not username:
        results.append(":information_source: Hugging Face: no username given, skipped")
        return

    if request.hf_access == "skip":
        results.append(f":information_source: Hugging Face: skipped for `{username}`, as selected")
        return

    if hf_service is None:
        errors.append(f":warning: Hugging Face not configured; add `{username}` by hand")
        return

    level = request.hf_access if request.hf_access in ACCESS_LEVELS else default_access_level(request.role)
    request.hf_access = level

    success, message, state = hf_service.grant_access(username, level)
    if not success:
        errors.append(f":x: Hugging Face access for `{username}` failed: {message}")
        return

    results.append(
        _record_hf_grant(request, username, level, state, message, hf_service.org_name)
    )


def _record_hf_grant(
    request: OnboardingRequest,
    username: str,
    level: str,
    state: str,
    message: Optional[str],
    org_name: str,
) -> str:
    """
    Record a successful `grant_access` on the request and word it for the admin.

    Sets the request's invitation and pending fields from the state that
    `HuggingFaceService.grant_access` returned, and returns the summary line.
    The person stays pending (`hf_senior_pending`) while something is still
    owed to them: a senior who has yet to accept an invitation, or one whose
    access is "incomplete" because a senior resource group does not exist.
    """
    if state in ("invited", "already_invited"):
        request.hf_invitation_sent = True
        request.hf_senior_pending = level == "senior"
        request.hf_pending_username = username if level == "senior" else ""
        if state == "invited":
            line = f":white_check_mark: Hugging Face email invitation sent to `{username}` ({level})"
        else:
            line = (
                f":white_check_mark: Hugging Face: `{username}` already has a pending "
                f"invitation to {org_name} ({level})"
            )
        if level == "senior":
            line += (
                ". The bot will finish the upgrade (contributor, backups group) "
                "after they accept"
            )
    elif state == "incomplete":
        request.hf_senior_pending = True
        request.hf_pending_username = username
        line = (
            f":warning: Hugging Face: `{username}` is already in {org_name}, set to {level} "
            f"except: {message}. The bot will add them once the group exists (it checks "
            "at startup and on each approval)"
        )
    else:
        request.hf_senior_pending = False
        request.hf_pending_username = ""
        line = f":white_check_mark: Hugging Face: `{username}` is already in {org_name}, set to {level}"
        if message:
            line += f" ({message})"
    return line


def _update_approval_message(client: WebClient, body: dict, status: str, request: OnboardingRequest):
    """Update the approval message to show the result."""
    channel = body["channel"]["id"]
    ts = body["message"]["ts"]

    hf_line = ""
    if request.huggingface_username:
        hf_line = f"\n*Hugging Face:* `{request.huggingface_username}`"
        if request.hf_access:
            hf_line += f" ({request.hf_access})"

    try:
        client.chat_update(
            channel=channel,
            ts=ts,
            text=f"Onboarding request from {request.name} - {status}",
            blocks=[
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f":white_check_mark: *Onboarding Request - {status}*\n\n"
                        f"*Member:* {request.name} (<@{request.slack_user_id}>)\n"
                        f"*GitHub:* `{request.github_username}`"
                        f"{hf_line}",
                    },
                },
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f"Status: {request.status.value}",
                        },
                    ],
                },
            ],
        )
    except SlackApiError as e:
        logger.error(f"Error updating approval message: {e}")


def _process_approval(
    client: WebClient,
    config: Config,
    request: OnboardingRequest,
    github_service: GitHubService,
    calendar_service: Optional[CalendarService],
    hf_service: Optional[HuggingFaceService] = None,
):
    """Process an approved onboarding request."""
    results = []
    errors = []

    # 0. Finish Hugging Face upgrades left over from earlier approvals
    for finished_name in finish_pending_seniors(get_storage(), hf_service):
        results.append(f":white_check_mark: Hugging Face: finished the contributor upgrade for {finished_name}")

    # 1. Send GitHub invitation
    success, error = github_service.invite_user(
        request.github_username,
        request.github_teams,
    )
    if success:
        results.append(f":white_check_mark: GitHub invitation sent to `{request.github_username}`")
        request.github_invitation_sent = True
    else:
        errors.append(f":x: GitHub invitation failed: {error}")
    save_request(request)

    # 1b. Give Hugging Face access
    _run_huggingface_step(request, hf_service, results, errors)
    save_request(request)

    # 2. Send calendar invitations
    if calendar_service and request.email:
        request.update_status(OnboardingStatus.CALENDAR_PENDING)
        save_request(request)

        # Use default permissions
        permissions = GoogleCalendarConfig.DEFAULT_PERMISSIONS.copy()
        request.calendar_permissions = permissions

        calendar_results = calendar_service.share_multiple_calendars(
            email=request.email,
            calendar_permissions=permissions,
        )

        for calendar_name, (cal_success, cal_error) in calendar_results.items():
            if cal_success:
                results.append(f":white_check_mark: Calendar '{calendar_name}' shared")
            else:
                errors.append(f":x: Calendar '{calendar_name}' failed: {cal_error}")

        request.calendar_invites_sent = True
        save_request(request)
    else:
        if not calendar_service:
            errors.append(":warning: Calendar service not configured")
        if not request.email:
            errors.append(":warning: No email address for calendar invitations")

    # 3. Prepare website content
    request.update_status(OnboardingStatus.READY_FOR_WEBSITE)
    save_request(request)

    website_ready = bool(request.bio_edited and request.photo_processed_path)
    if website_ready:
        results.append(":white_check_mark: Photo and bio ready for website")
    else:
        missing = []
        if not request.bio_edited:
            missing.append("edited bio")
        if not request.photo_processed_path:
            missing.append("processed photo")
        errors.append(f":warning: Website content incomplete: missing {', '.join(missing)}")

    # Notify admin of results
    summary_blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"Onboarding Progress: {request.name}",
            },
        },
    ]

    if results:
        summary_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Completed:*\n" + "\n".join(results),
            },
        })

    if errors:
        summary_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Issues:*\n" + "\n".join(errors),
            },
        })

    # Add website preview button if ready
    if website_ready:
        request.update_status(OnboardingStatus.WEBSITE_PENDING)
        save_request(request)

        summary_blocks.append({"type": "divider"})
        summary_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":globe_with_meridians: *Website Profile Ready*\n"
                "Photo and bio are ready. Click below to preview and create a PR.",
            },
        })
        summary_blocks.append({
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Preview Website Changes"},
                    "style": "primary",
                    "action_id": "preview_website_changes",
                    "value": request.slack_user_id,
                },
            ],
        })

    try:
        client.chat_postMessage(
            channel=config.slack.admin_user_id,
            text=f"Onboarding progress for {request.name}",
            blocks=summary_blocks,
        )
    except SlackApiError as e:
        logger.error(f"Error sending progress update: {e}")

    # Notify the new member
    member_blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":tada: *Your onboarding has been approved!*",
            },
        },
    ]

    if request.github_invitation_sent:
        member_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":octocat: *GitHub:* Check your email for an invitation to join the ContextLab organization. "
                "Once you accept, you'll have access to our repositories.",
            },
        })

    if request.hf_invitation_sent:
        hf_org = hf_service.org_name if hf_service else "contextlab"
        member_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f":hugging_face: *Hugging Face:* Check your email for an invitation from Hugging Face "
                f"to join the {hf_org} organization. You need to accept it to get access to the lab's "
                "shared storage.",
            },
        })

    if request.calendar_invites_sent:
        member_blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":calendar: *Calendars:* You should receive invitations to the lab calendars shortly. "
                "Add them to your Google Calendar to stay up to date.",
            },
        })

    member_blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": ":globe_with_meridians: *Website:* Your profile will be added to context-lab.com soon!",
        },
    })

    try:
        client.chat_postMessage(
            channel=request.slack_channel_id,
            text="Your onboarding has been approved!",
            blocks=member_blocks,
        )
    except SlackApiError as e:
        logger.error(f"Error notifying member: {e}")

    # Mark as completed only if no errors and no pending website PR
    if not errors and not website_ready:
        request.update_status(OnboardingStatus.COMPLETED)
        save_request(request)
