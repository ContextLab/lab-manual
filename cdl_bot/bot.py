#!/usr/bin/env python3
"""
CDL Onboarding Bot - Main Entry Point

A Slack bot for automating the onboarding process for new CDL lab members.

Features:
- /cdl-onboard @user - Start onboarding a new member (admin only)
- /cdl-offboard - Start offboarding process (self or admin)
- Interactive forms for collecting member information
- Admin approval workflow for all actions
- GitHub organization invitations
- Hugging Face organization access
- Google Calendar sharing
- Photo processing (hand-drawn green borders)
- Bio editing via Dartmouth Chat, or the same model run locally

Usage:
    python -m cdl_bot.bot

Environment Variables Required:
    SLACK_BOT_TOKEN - Slack bot OAuth token (xoxb-...)
    SLACK_APP_TOKEN - Slack app-level token (xapp-...)
    SLACK_ADMIN_USER_ID - Slack user ID of the admin
    GITHUB_TOKEN - GitHub personal access token with admin:org scope

Optional Environment Variables:
    GOOGLE_CREDENTIALS_FILE - Path to Google service account JSON
    GOOGLE_CALENDAR_* - Calendar IDs for each calendar
    HF_ORG_TOKEN - Hugging Face token for organization access
    HF_ORG_NAME, HF_SHARED_GROUP, HF_BACKUP_GROUP - Hugging Face organization,
        shared resource group, and backups resource group (seniors only)
    DARTMOUTH_CHAT_API_KEY - Dartmouth Chat key for bio editing
    CDL_LOCAL_LLM_URL, CDL_LOCAL_LLM_MODEL - Local model used when Dartmouth
        Chat is down or no key is set
"""

import logging
import sys
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from .config import get_config, Config
from .handlers.onboard import register_onboard_handlers
from .handlers.approval import register_approval_handlers, create_hf_service, finish_pending_seniors
from .handlers.offboard import register_offboard_handlers
from .handlers.workflow_step import register_workflow_step_handlers
from .handlers.workflow_listener import register_workflow_listener_handlers
from .handlers.website_approval import register_website_approval_handlers
from .handlers.schedule import register_schedule_handlers
from .storage import get_storage
from .startup_queue import process_startup_queue, StartupQueueProcessor, register_startup_queue_handlers

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)


def create_app(config: Config) -> App:
    """
    Create and configure the Slack Bolt app.

    Args:
        config: Application configuration

    Returns:
        Configured Slack Bolt App instance
    """
    app = App(token=config.slack.bot_token)

    # Register all handlers
    register_onboard_handlers(app, config)
    register_approval_handlers(app, config)
    register_offboard_handlers(app, config)
    register_workflow_step_handlers(app, config)
    register_workflow_listener_handlers(app, config)
    register_website_approval_handlers(app, config)
    register_schedule_handlers(app, config)
    register_startup_queue_handlers(app, config)

    # Add a health check command
    @app.command("/cdl-ping")
    def handle_ping(ack, respond):
        """Simple health check command."""
        ack()
        respond("Pong! CDL Onboarding Bot is running.")

    # Add help command
    @app.command("/cdl-help")
    def handle_help(ack, respond, command):
        """Show help information."""
        ack()

        user_id = command["user_id"]
        is_admin = user_id == config.slack.admin_user_id

        help_text = """*CDL Onboarding Bot Help*

*Available Commands:*

`/cdl-onboard @user` - Start onboarding a new lab member
  • Opens a form for the member to fill out their info
  • Collects GitHub username, Hugging Face username (optional), bio, photo, and website URL
  • Sends request to admin for approval

`/cdl-offboard` - Start the offboarding process
  • Can be initiated by the member leaving or by admin
  • Admin selects which access to revoke
  • Generates a checklist for manual steps

`/cdl-schedule` - Start term meeting scheduling (director only)

`/cdl-ping` - Check if the bot is running

`/cdl-help` - Show this help message
"""

        if is_admin:
            help_text += """
*Admin-Only Features:*
• Approve/reject onboarding requests
• Select GitHub teams for new members
• Select Hugging Face access (senior, member, or skip) for new members
• Initiate offboarding for any member
• Request changes to submitted information
"""

        respond(help_text)

    # Log errors
    @app.error
    def handle_error(error, body, logger):
        """Handle errors in Slack event processing."""
        logger.exception(f"Error processing Slack event: {error}")
        logger.debug(f"Request body: {body}")

    logger.info("Slack app created and handlers registered")
    return app


def main():
    """Main entry point for the bot."""
    logger.info("Starting CDL Onboarding Bot...")

    try:
        config = get_config()
        logger.info("Configuration loaded successfully")

        # Log which optional services are available
        if config.google_calendar:
            logger.info("Google Calendar integration enabled")
        else:
            logger.warning("Google Calendar integration not configured")

        # `config.anthropic` keeps its name from before bios moved to
        # Dartmouth's service (see config.py); only the wording was stale.
        from .services import dartmouth_chat

        local_ready = dartmouth_chat.local_model_available()
        local_name = (
            f"local model {dartmouth_chat.LOCAL_MODEL} at "
            f"{dartmouth_chat.LOCAL_BASE_URL}"
        )
        if config.anthropic and config.anthropic.api_key:
            if local_ready:
                logger.info(
                    f"Bio editing enabled (chat.dartmouth.edu, then the {local_name})"
                )
            else:
                logger.warning(
                    "Bio editing enabled (chat.dartmouth.edu), with nothing to "
                    f"fall back on if it is down: the {local_name} is not being served"
                )
        elif local_ready:
            logger.info(
                f"Bio editing enabled ({local_name}; DARTMOUTH_CHAT_API_KEY is not set)"
            )
        else:
            logger.warning(f"Bio editing unavailable: {dartmouth_chat.no_llm_message()}")

        if config.huggingface:
            logger.info("Hugging Face integration enabled")
        else:
            logger.warning("Hugging Face integration not configured (set HF_ORG_TOKEN)")

        # Create the app
        app = create_app(config)

        # Finish Hugging Face upgrades for seniors who accepted their
        # invitation while the bot was not looking (never fatal)
        try:
            finished = finish_pending_seniors(get_storage(), create_hf_service(config))
            if finished:
                logger.info(f"Finished Hugging Face upgrades for: {', '.join(finished)}")
        except Exception as e:
            logger.error(f"Error finishing pending Hugging Face upgrades: {e}")

        # Process any missed workflow submissions from when bot was offline
        from slack_sdk import WebClient
        client = WebClient(token=config.slack.bot_token)
        missed_count = process_startup_queue(client, config)
        if missed_count > 0:
            logger.info(f"Queued {missed_count} missed workflow submissions for processing")

        # Start the bot in Socket Mode
        handler = SocketModeHandler(app, config.slack.app_token)
        logger.info("Bot started in Socket Mode. Press Ctrl+C to stop.")
        handler.start()

    except ValueError as e:
        logger.error(f"Configuration error: {e}")
        logger.error("Please check your environment variables and .env file")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("Bot stopped by user")
        sys.exit(0)
    except Exception as e:
        logger.exception(f"Unexpected error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
