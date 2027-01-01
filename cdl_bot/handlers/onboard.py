"""
Onboarding workflow handlers for Slack.

Manages the multi-step onboarding process:
1. Collect member information
2. Validate GitHub username
3. Request admin approval
4. Process invitations and bio/photo
"""

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from slack_bolt import App
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from ..config import Config
from ..models.onboarding_request import OnboardingRequest, OnboardingStatus
from ..services.github_service import GitHubService
from ..services.huggingface_service import (
    normalize_username as normalize_hf_username,
    validate_username as validate_hf_username,
)
from ..services.image_service import ImageService
from ..services.bio_service import BioService
from ..storage import get_request, save_request, delete_request
from .approval import build_hf_access_block

logger = logging.getLogger(__name__)


def register_onboard_handlers(app: App, config: Config):
    """Register all onboarding-related handlers with the Slack app."""

    github_service = GitHubService(config.github.token, config.github.org_name)
    image_service = ImageService(
        config.border_color, config.border_width,
        website_repo_path=config.website_repo_path,
    )
    bio_service = None
    if config.anthropic:
        bio_service = BioService(config.anthropic.api_key, config.anthropic.model)

    # Slash command to start onboarding
    @app.command("/cdl-onboard")
    def handle_onboard_command(ack, command, client: WebClient, respond):
        """Handle the /cdl-onboard slash command."""
        ack()

        user_id = command["user_id"]
        text = command.get("text", "").strip()
        logger.info(f"Onboard command from {user_id}, text: '{text}'")

        # Check if user is admin
        if user_id != config.slack.admin_user_id:
            respond("Only the lab admin can initiate onboarding.")
            return

        # Parse mentioned user from text
        # Slack may send mentions as <@U12345|username>, <@U12345>,
        # or just @username (common in slash commands where Slack doesn't
        # auto-convert mentions to the <@...> format)
        import re
        target_user_id = None
        mention_match = re.search(r'<@([A-Z0-9]+)(?:\|[^>]*)?>', text)
        if mention_match:
            target_user_id = mention_match.group(1)
        elif text.startswith("@") or text:
            # Try to look up user by name/display name
            search_name = text.lstrip("@").strip()
            if search_name:
                try:
                    users_resp = client.users_list()
                    for member in users_resp["members"]:
                        if member.get("deleted") or member.get("is_bot"):
                            continue
                        name = member.get("name", "")
                        display_name = member.get("profile", {}).get("display_name", "")
                        real_name = member.get("real_name", "")
                        if search_name.lower() in (
                            name.lower(),
                            display_name.lower(),
                            real_name.lower(),
                        ):
                            target_user_id = member["id"]
                            logger.info(f"Resolved '{search_name}' to user {target_user_id} ({real_name})")
                            break
                except SlackApiError as e:
                    logger.error(f"Error looking up user: {e}")

        if not target_user_id:
            respond(
                "Please specify the Slack user to onboard. "
                "Usage: `/cdl-onboard @username`"
            )
            return

        # Get user info
        try:
            user_info = client.users_info(user=target_user_id)
            user_name = user_info["user"]["real_name"] or user_info["user"]["name"]
            user_email = user_info["user"].get("profile", {}).get("email", "")
        except SlackApiError as e:
            respond(f"Error getting user info: {e}")
            return

        # Check if user already has an active request
        existing_request = get_request(target_user_id)
        if existing_request:
            respond(
                f"User <@{target_user_id}> already has an active onboarding request "
                f"(status: {existing_request.status.value})"
            )
            return

        # Open DM with the new member
        try:
            dm_response = client.conversations_open(users=[target_user_id])
            dm_channel = dm_response["channel"]["id"]
        except SlackApiError as e:
            respond(f"Error opening DM with user: {e}")
            return

        # Create onboarding request
        request = OnboardingRequest(
            slack_user_id=target_user_id,
            slack_channel_id=dm_channel,
            name=user_name,
            email=user_email,
        )
        save_request(request)

        # Send welcome message to the new member
        welcome_blocks = _build_welcome_message(user_name)
        try:
            client.chat_postMessage(
                channel=dm_channel,
                text=f"Welcome to the CDL, {user_name}!",
                blocks=welcome_blocks,
            )
        except SlackApiError as e:
            logger.error(f"Error sending welcome message: {e}")

        respond(f"Started onboarding for <@{target_user_id}>. They've been sent the welcome message.")

    # Dynamic form updates — show/hide grad fields based on role selection
    @app.action("role_select")
    def handle_role_select(ack, body, client: WebClient):
        """Update the form when role is selected to show/hide grad fields."""
        ack()
        selected_role = body["actions"][0]["selected_option"]["value"]
        logger.info(f"Role selected: {selected_role}")
        client.views_update(
            view_id=body["view"]["id"],
            view={
                "type": "modal",
                "callback_id": "onboarding_form",
                "title": {"type": "plain_text", "text": "CDL Onboarding"},
                "submit": {"type": "plain_text", "text": "Submit"},
                "close": {"type": "plain_text", "text": "Cancel"},
                "blocks": _build_form_blocks(role=selected_role),
            },
        )

    @app.action("grad_type_select")
    def handle_grad_type_select(ack, body, client: WebClient):
        """Update the form when grad type is selected to show/hide masters field."""
        ack()
        selected_grad_type = body["actions"][0]["selected_option"]["value"]
        logger.info(f"Grad type selected: {selected_grad_type}")
        client.views_update(
            view_id=body["view"]["id"],
            view={
                "type": "modal",
                "callback_id": "onboarding_form",
                "title": {"type": "plain_text", "text": "CDL Onboarding"},
                "submit": {"type": "plain_text", "text": "Submit"},
                "close": {"type": "plain_text", "text": "Cancel"},
                "blocks": _build_form_blocks(role="Graduate Student", grad_type=selected_grad_type),
            },
        )

    # Handle the onboarding form submission
    @app.view("onboarding_form")
    def handle_onboarding_form(ack, body, client: WebClient, view):
        """Handle submission of the onboarding information form."""
        ack()

        user_id = body["user"]["id"]
        request = get_request(user_id)

        if not request:
            logger.error(f"No onboarding request found for user {user_id}")
            return

        # Extract form values
        values = view["state"]["values"]

        # Get role info
        role = values.get("role_block", {}).get("role_select", {}).get("selected_option", {}).get("value", "")
        grad_type = values.get("grad_type_block", {}).get("grad_type_select", {}).get("selected_option", {})
        grad_type = grad_type.get("value", "") if grad_type else ""
        grad_field = values.get("grad_field_block", {}).get("grad_field_input", {}).get("value", "")

        # Get GitHub username
        github_username = values.get("github_block", {}).get("github_input", {}).get("value", "")

        # Get Hugging Face username (optional); accepts @name or a profile URL
        huggingface_username = normalize_hf_username(
            values.get("huggingface_block", {}).get("huggingface_input", {}).get("value") or ""
        )

        # Get bio
        bio_raw = values.get("bio_block", {}).get("bio_input", {}).get("value", "")

        # Get website URL (optional)
        website_url = values.get("website_block", {}).get("website_input", {}).get("value", "")

        # Validate role-specific fields
        if role == "Graduate Student" and not grad_type:
            try:
                client.chat_postMessage(
                    channel=request.slack_channel_id,
                    text="Please select your graduate program type (Doctoral or Masters).",
                    blocks=[
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": ":warning: *Missing Information*\n\nAs a Graduate Student, please select whether you're in a Doctoral or Masters program.",
                            },
                        },
                        {
                            "type": "actions",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Update Form"},
                                    "action_id": "retry_github_username",
                                }
                            ],
                        },
                    ],
                )
            except SlackApiError as e:
                logger.error(f"Error sending validation error: {e}")
            return

        if grad_type == "Masters" and not grad_field:
            try:
                client.chat_postMessage(
                    channel=request.slack_channel_id,
                    text="Please provide your Masters program field.",
                    blocks=[
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": ":warning: *Missing Information*\n\nAs a Masters student, please provide your program/field (e.g., Quantitative Biomedical Sciences).",
                            },
                        },
                        {
                            "type": "actions",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Update Form"},
                                    "action_id": "retry_github_username",
                                }
                            ],
                        },
                    ],
                )
            except SlackApiError as e:
                logger.error(f"Error sending validation error: {e}")
            return

        # Validate GitHub username
        is_valid, error_msg = github_service.validate_username(github_username)

        if not is_valid:
            # Send error message and re-prompt
            try:
                client.chat_postMessage(
                    channel=request.slack_channel_id,
                    text=f"The GitHub username '{github_username}' was not found. Please check and try again.",
                    blocks=[
                        {
                            "type": "section",
                            "text": {
                                "type": "mrkdwn",
                                "text": f":warning: *GitHub username not found*\n\nThe username `{github_username}` doesn't exist on GitHub. Please double-check the spelling and try again.",
                            },
                        },
                        {
                            "type": "actions",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Try Again"},
                                    "action_id": "retry_github_username",
                                }
                            ],
                        },
                    ],
                )
            except SlackApiError as e:
                logger.error(f"Error sending validation error: {e}")
            return

        # Validate Hugging Face username (only when one was given)
        if huggingface_username:
            is_valid, error_msg = validate_hf_username(huggingface_username)

            if not is_valid:
                # Send error message and re-prompt
                try:
                    client.chat_postMessage(
                        channel=request.slack_channel_id,
                        text=f"The Hugging Face username '{huggingface_username}' could not be confirmed. Please check and try again.",
                        blocks=[
                            {
                                "type": "section",
                                "text": {
                                    "type": "mrkdwn",
                                    "text": f":warning: *Hugging Face username not confirmed*\n\nThe username `{huggingface_username}` could not be confirmed on Hugging Face ({error_msg}). Please double-check the spelling and try again, or leave the field empty if you don't have an account.",
                                },
                            },
                            {
                                "type": "actions",
                                "elements": [
                                    {
                                        "type": "button",
                                        "text": {"type": "plain_text", "text": "Try Again"},
                                        "action_id": "retry_github_username",
                                    }
                                ],
                            },
                        ],
                    )
                except SlackApiError as e:
                    logger.error(f"Error sending validation error: {e}")
                return

        # Update the request
        request.github_username = github_username
        request.huggingface_username = huggingface_username
        # A resubmitted form needs a fresh approval. Drop any Hugging Face
        # access chosen for, or upgrade still owed to, the earlier submission.
        request.hf_access = ""
        request.hf_senior_pending = False
        request.hf_pending_username = ""
        request.bio_raw = bio_raw
        request.website_url = website_url
        request.role = role
        request.grad_type = grad_type
        request.grad_field = grad_field
        request.start_year = datetime.now().year
        request.update_status(OnboardingStatus.PENDING_APPROVAL)
        save_request(request)

        # Process the bio if we have the service
        if bio_service and bio_raw:
            edited_bio, bio_error = bio_service.edit_bio(bio_raw, request.name)
            if edited_bio:
                request.bio_edited = edited_bio
                save_request(request)
            else:
                logger.warning(f"Bio editing failed: {bio_error}")

        # Check if a photo already exists in the website repo
        existing_photo = image_service.find_existing_photo(request.name)
        has_bordered_photo = existing_photo and image_service.is_photo_bordered(existing_photo)

        if has_bordered_photo:
            request.photo_processed_path = existing_photo
            save_request(request)
            photo_status = ":white_check_mark: *Photo:* Found your existing photo — looks great!"
        elif existing_photo:
            # Photo exists but needs border processing
            try:
                output_path = config.output_dir / f"{request.slack_user_id}_photo.png"
                processed = image_service.add_hand_drawn_border(existing_photo, output_path)
                request.photo_processed_path = processed
                save_request(request)
                photo_status = ":white_check_mark: *Photo:* Found and processed your photo!"
            except Exception as e:
                logger.error(f"Error processing existing photo: {e}")
                photo_status = (
                    ":camera: *Photo:* Please upload a profile photo by sending it "
                    "as a message in this conversation. It will be automatically "
                    "cropped and styled to match the lab website."
                )
        else:
            photo_status = (
                ":camera: *Photo:* Please upload a profile photo by sending it "
                "as a message in this conversation. It will be automatically "
                "cropped and styled to match the lab website."
            )

        # Send confirmation to the new member
        try:
            client.chat_postMessage(
                channel=request.slack_channel_id,
                text="Thanks! Your information has been submitted for approval.",
                blocks=[
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": ":white_check_mark: *Information Received*\n\nYour onboarding information has been submitted. The lab admin will review it shortly.",
                        },
                    },
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": (
                                f"*What's next:*\n"
                                f"• GitHub: Invitation to ContextLab organization\n"
                                f"• Hugging Face: Invitation to the contextlab organization (if you gave a username)\n"
                                f"• Calendar: Access to lab calendars\n"
                                f"• Website: Your bio will be added to the people page\n\n"
                                f"{photo_status}"
                            ),
                        },
                    },
                ],
            )
        except SlackApiError as e:
            logger.error(f"Error sending confirmation: {e}")

        # Send approval request to admin
        _send_approval_request(client, config, request, github_service)

    # Handle retry GitHub username button
    @app.action("retry_github_username")
    def handle_retry_github(ack, body, client: WebClient):
        """Handle the retry GitHub username button."""
        ack()
        user_id = body["user"]["id"]
        request = get_request(user_id)

        if request:
            # Re-open the form modal
            _open_onboarding_form(client, body["trigger_id"], request)

    # Handle file uploads (for photo)
    @app.event("file_shared")
    def handle_file_shared(event, client: WebClient, say):
        """Handle when a file is shared in a DM with the bot."""
        file_id = event.get("file_id")
        channel_id = event.get("channel_id")
        user_id = event.get("user_id")

        request = get_request(user_id)
        if not request or request.slack_channel_id != channel_id:
            return  # Not an onboarding conversation

        # Get file info
        try:
            file_info = client.files_info(file=file_id)
            file_data = file_info["file"]
        except SlackApiError as e:
            logger.error(f"Error getting file info: {e}")
            return

        # Check if it's an image
        mimetype = file_data.get("mimetype", "")
        if not mimetype.startswith("image/"):
            say(
                channel=channel_id,
                text="Please upload an image file (JPEG, PNG, etc.) for your profile photo.",
            )
            return

        # Download the file
        file_url = file_data.get("url_private_download")
        if not file_url:
            logger.error("No download URL for file")
            return

        try:
            # Download using Slack token
            import requests

            headers = {"Authorization": f"Bearer {config.slack.bot_token}"}
            response = requests.get(file_url, headers=headers)
            response.raise_for_status()

            # Save to temp file
            suffix = Path(file_data.get("name", "photo.jpg")).suffix
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(response.content)
                tmp_path = Path(tmp.name)

            # Validate the image
            is_valid, error_msg = image_service.validate_image(tmp_path)
            if not is_valid:
                say(channel=channel_id, text=f"Image validation failed: {error_msg}")
                tmp_path.unlink()
                return

            # Save original path
            request.photo_original_path = tmp_path
            save_request(request)

            # Process the photo
            output_path = config.output_dir / f"{request.slack_user_id}_photo.png"
            processed_path = image_service.add_hand_drawn_border(
                tmp_path, output_path, seed=hash(request.slack_user_id)
            )
            request.photo_processed_path = processed_path
            save_request(request)

            # Upload the processed photo back to show the user
            try:
                client.files_upload_v2(
                    channel=channel_id,
                    file=str(processed_path),
                    title="Your processed profile photo",
                    initial_comment=":camera: Here's how your photo will look on the website with the CDL border!",
                )
            except SlackApiError as e:
                logger.error(f"Error uploading processed photo: {e}")

            say(
                channel=channel_id,
                text="Photo received and processed! If you're happy with it, we'll use this for the website.",
            )

        except Exception as e:
            logger.error(f"Error processing photo: {e}")
            say(channel=channel_id, text=f"Error processing photo: {e}")

    # Button to open the onboarding form
    @app.action("open_onboarding_form")
    def handle_open_form(ack, body, client: WebClient):
        """Handle the button to open the onboarding form."""
        ack()
        user_id = body["user"]["id"]
        request = get_request(user_id)

        if request:
            _open_onboarding_form(client, body["trigger_id"], request)


def _build_welcome_message(user_name: str) -> list:
    """Build the welcome message blocks."""
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f":wave: *Welcome to the Contextual Dynamics Lab, {user_name}!*",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "I'm the CDL onboarding bot. I'll help you get set up with:\n\n"
                "• *GitHub:* Access to the ContextLab organization\n"
                "• *Hugging Face:* Access to the contextlab organization (optional; have your username ready if you have an account)\n"
                "• *Calendars:* Access to lab calendars\n"
                "• *Website:* Adding your profile to context-lab.com",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "To get started, I'll need some information from you. Click the button below to fill out the form.",
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Start Onboarding"},
                    "style": "primary",
                    "action_id": "open_onboarding_form",
                }
            ],
        },
    ]


def _build_form_blocks(role=None, grad_type=None):
    """Build the onboarding form blocks, conditionally showing grad fields."""
    role_options = [
        {"text": {"type": "plain_text", "text": "Graduate Student"}, "value": "Graduate Student"},
        {"text": {"type": "plain_text", "text": "Undergraduate"}, "value": "Undergraduate"},
        {"text": {"type": "plain_text", "text": "Postdoctoral Researcher"}, "value": "Postdoctoral Researcher"},
        {"text": {"type": "plain_text", "text": "Lab Manager"}, "value": "Lab Manager"},
        {"text": {"type": "plain_text", "text": "Research Scientist"}, "value": "Research Scientist"},
    ]

    role_element = {
        "type": "static_select",
        "action_id": "role_select",
        "placeholder": {"type": "plain_text", "text": "Select your role"},
        "options": role_options,
    }
    if role:
        role_element["initial_option"] = next(
            (o for o in role_options if o["value"] == role), None
        )

    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "Please provide the following information for your CDL profile.",
            },
        },
        {
            "type": "input",
            "block_id": "role_block",
            "dispatch_action": True,
            "element": role_element,
            "label": {"type": "plain_text", "text": "Your Role in the Lab"},
        },
    ]

    # Show grad type only for Graduate Students
    if role == "Graduate Student":
        grad_type_options = [
            {"text": {"type": "plain_text", "text": "Doctoral"}, "value": "Doctoral"},
            {"text": {"type": "plain_text", "text": "Masters"}, "value": "Masters"},
        ]
        grad_type_element = {
            "type": "static_select",
            "action_id": "grad_type_select",
            "placeholder": {"type": "plain_text", "text": "Select program type"},
            "options": grad_type_options,
        }
        if grad_type:
            grad_type_element["initial_option"] = next(
                (o for o in grad_type_options if o["value"] == grad_type), None
            )
        blocks.append({
            "type": "input",
            "block_id": "grad_type_block",
            "dispatch_action": True,
            "element": grad_type_element,
            "label": {"type": "plain_text", "text": "Graduate Program Type"},
        })

        # Show masters field only for Masters students
        if grad_type == "Masters":
            blocks.append({
                "type": "input",
                "block_id": "grad_field_block",
                "element": {
                    "type": "plain_text_input",
                    "action_id": "grad_field_input",
                    "placeholder": {"type": "plain_text", "text": "e.g., Quantitative Biomedical Sciences"},
                },
                "label": {"type": "plain_text", "text": "Masters Program/Field"},
            })

    # Common fields (always shown)
    blocks.extend([
        {
            "type": "input",
            "block_id": "github_block",
            "element": {
                "type": "plain_text_input",
                "action_id": "github_input",
                "placeholder": {"type": "plain_text", "text": "e.g., octocat"},
            },
            "label": {"type": "plain_text", "text": "GitHub Username"},
            "hint": {"type": "plain_text", "text": "Your GitHub username (not email). We'll invite you to the ContextLab organization."},
        },
        {
            "type": "input",
            "block_id": "huggingface_block",
            "optional": True,
            "element": {
                "type": "plain_text_input",
                "action_id": "huggingface_input",
                "placeholder": {"type": "plain_text", "text": "e.g., julien-c"},
            },
            "label": {"type": "plain_text", "text": "Hugging Face Username (optional)"},
            "hint": {"type": "plain_text", "text": "Your Hugging Face username, if you have an account. We'll invite you to the contextlab organization."},
        },
        {
            "type": "input",
            "block_id": "bio_block",
            "element": {
                "type": "plain_text_input",
                "action_id": "bio_input",
                "multiline": True,
                "placeholder": {"type": "plain_text", "text": "Tell us about yourself and your research interests..."},
            },
            "label": {"type": "plain_text", "text": "Short Bio for the lab web page"},
            "hint": {"type": "plain_text", "text": "3-4 sentences about yourself and your research interests. We'll edit it for style consistency."},
        },
        {
            "type": "input",
            "block_id": "website_block",
            "optional": True,
            "element": {
                "type": "plain_text_input",
                "action_id": "website_input",
                "placeholder": {"type": "plain_text", "text": "https://your-website.com"},
            },
            "label": {"type": "plain_text", "text": "Personal Website (optional)"},
            "hint": {"type": "plain_text", "text": "If you have a personal website, we'll link to it from your profile."},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":camera: *Photo:* After submitting this form, please send a profile photo via DM to Jeremy.",
            },
        },
    ])

    return blocks


def _open_onboarding_form(client: WebClient, trigger_id: str, request: OnboardingRequest):
    """Open the onboarding information form modal."""
    try:
        client.views_open(
            trigger_id=trigger_id,
            view={
                "type": "modal",
                "callback_id": "onboarding_form",
                "title": {"type": "plain_text", "text": "CDL Onboarding"},
                "submit": {"type": "plain_text", "text": "Submit"},
                "close": {"type": "plain_text", "text": "Cancel"},
                "blocks": _build_form_blocks(),
            },
        )
    except SlackApiError as e:
        logger.error(f"Error opening modal: {e}")


def _format_role_display(request: OnboardingRequest) -> str:
    """Format role for display, including grad type/field if applicable."""
    if not request.role:
        return "Not provided"

    role_str = request.role
    if request.role == "Graduate Student" and request.grad_type:
        role_str = f"Graduate Student ({request.grad_type})"
        if request.grad_type == "Masters" and request.grad_field:
            role_str += f" - {request.grad_field}"

    return role_str


def _send_approval_request(
    client: WebClient,
    config: Config,
    request: OnboardingRequest,
    github_service: GitHubService,
):
    """Send an approval request to the admin."""
    # Get GitHub teams for the checkboxes
    teams = github_service.get_teams()

    # Build team options
    team_options = []
    initial_options = []
    for team in teams:
        option = {
            "text": {"type": "plain_text", "text": team["name"]},
            "value": str(team["id"]),
        }
        team_options.append(option)
        if team["name"] == config.github.default_team:
            initial_options.append(option)

    # Build the approval message
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": ":clipboard: New Onboarding Request",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*{request.name}* (<@{request.slack_user_id}>) has submitted their onboarding information.",
            },
        },
        {"type": "divider"},
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*GitHub Username:* `{request.github_username}`\n"
                f"*Hugging Face Username:* `{request.huggingface_username or 'Not provided'}`\n"
                f"*Email:* {request.email or 'Not provided'}\n"
                f"*Website:* {request.website_url or 'None'}\n"
                f"*Role:* {_format_role_display(request)}",
            },
        },
    ]

    # Add bio section
    if request.bio_raw:
        bio_preview = request.bio_raw[:300] + "..." if len(request.bio_raw) > 300 else request.bio_raw
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Original Bio:*\n>{bio_preview}",
            },
        })

    if request.bio_edited:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*Edited Bio (for website):*\n>{request.bio_edited}",
            },
        })

    # Photo status
    if request.photo_processed_path and Path(request.photo_processed_path).exists():
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":white_check_mark: *Photo:* Processed and ready",
            },
        })
    else:
        blocks.append({
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":warning: *Photo:* Not yet received — member has been prompted to upload",
            },
        })

    blocks.append({"type": "divider"})

    # GitHub team selection
    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": "*Select GitHub teams to add this member to:*",
        },
        "accessory": {
            "type": "checkboxes",
            "action_id": "github_teams_select",
            "options": team_options[:10],  # Slack limits to 10 options
            "initial_options": initial_options,
        },
    })

    # Hugging Face access level (only when a username was given)
    hf_access_block = build_hf_access_block(request)
    if hf_access_block:
        blocks.append(hf_access_block)

    # Calendar permissions (using default values)
    blocks.append({
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": "*Calendar Permissions (defaults):*\n"
            "• Contextual Dynamics Lab: Read-only\n"
            "• Out of lab: Edit\n"
            "• CDL Resources: Edit",
        },
    })

    blocks.append({"type": "divider"})

    # Action buttons
    blocks.append({
        "type": "actions",
        "block_id": f"approval_actions_{request.slack_user_id}",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Approve"},
                "style": "primary",
                "action_id": "approve_onboarding",
                "value": request.slack_user_id,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Reject"},
                "style": "danger",
                "action_id": "reject_onboarding",
                "value": request.slack_user_id,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Request Changes"},
                "action_id": "request_changes_onboarding",
                "value": request.slack_user_id,
            },
        ],
    })

    # Send to admin
    try:
        result = client.chat_postMessage(
            channel=config.slack.admin_user_id,
            text=f"New onboarding request from {request.name}",
            blocks=blocks,
        )
        request.admin_approval_message_ts = result["ts"]
        save_request(request)
    except SlackApiError as e:
        logger.error(f"Error sending approval request: {e}")
