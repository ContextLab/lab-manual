#!/bin/bash
# Start (or restart) CDL Bot — the one command to run.
#
# Usage: ./start-cdl-bot.sh                      (from any directory)
#        ./start-cdl-bot.sh --enable-autostart     start the bot at every login
#        ./start-cdl-bot.sh --disable-autostart    stop starting it at login
#
# Safe to run any time. It creates the virtual environment and installs the
# bot on first run (and reinstalls when pyproject.toml changes), checks the
# credentials in cdl_bot/.env, restarts the bot so it runs the current code,
# and confirms that the bot can sign in to Slack.
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

VENV="$SCRIPT_DIR/venv"
ENV_FILE="$SCRIPT_DIR/cdl_bot/.env"
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

step() { echo -e "\n${GREEN}▸ $1${NC}"; }
warn() { echo -e "${YELLOW}  ⚠ $1${NC}"; }
fail() { echo -e "${RED}  ✗ $1${NC}"; }

print_slack_setup() {
    echo -e "${YELLOW}Slack App Setup Instructions:${NC}"
    echo ""
    echo "  1. Go to https://api.slack.com/apps"
    echo "  2. Create a new app (or import cdl_bot/manifest.json)"
    echo "  3. Enable Socket Mode → create app-level token (connections:write)"
    echo "  4. Add Bot Token Scopes: chat:write, commands, users:read,"
    echo "     users:read.email, im:write, im:history, files:read,"
    echo "     files:write, workflow.steps:execute, reactions:read"
    echo "  5. Add Event Subscriptions: file_shared, function_executed"
    echo "  6. Create Slash Commands:"
    echo "     /cdl-onboard, /cdl-offboard, /cdl-schedule, /cdl-ping, /cdl-help"
    echo "  7. Enable Interactivity"
    echo "  8. Install app to workspace"
    echo "  9. Copy tokens to cdl_bot/.env"
    echo ""
}

# ── Start at login (macOS LaunchAgent) ──────────────────────────────────────
# The agent runs this script once at login with --wait-for-network. The bot
# detaches into its own process group, so it keeps running after the agent's
# run of this script exits (AbandonProcessGroup keeps launchd from cleaning
# it up anyway).
AGENT_LABEL="com.contextlab.cdl-bot"
AGENT_PLIST="$HOME/Library/LaunchAgents/$AGENT_LABEL.plist"
AGENT_LOG="$HOME/Library/Logs/cdl-bot-autostart.log"

case "${1:-}" in
    --enable-autostart)
        mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
        cat > "$AGENT_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$AGENT_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$SCRIPT_DIR/start-cdl-bot.sh</string>
        <string>--wait-for-network</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>AbandonProcessGroup</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$AGENT_LOG</string>
    <key>StandardErrorPath</key>
    <string>$AGENT_LOG</string>
</dict>
</plist>
PLIST
        plutil -lint -s "$AGENT_PLIST"
        launchctl bootout "gui/$(id -u)/$AGENT_LABEL" 2>/dev/null || true
        # Loading the agent also runs it once now (RunAtLoad), which restarts the bot.
        launchctl bootstrap "gui/$(id -u)" "$AGENT_PLIST"
        echo -e "${GREEN}CDL Bot will now start automatically at login.${NC}"
        echo "  It is (re)starting now too. Its output goes to: $AGENT_LOG"
        echo "  To turn this off: $SCRIPT_DIR/start-cdl-bot.sh --disable-autostart"
        exit 0
        ;;
    --disable-autostart)
        launchctl bootout "gui/$(id -u)/$AGENT_LABEL" 2>/dev/null || true
        rm -f "$AGENT_PLIST"
        echo "CDL Bot will no longer start at login (a running bot keeps running)."
        exit 0
        ;;
    --wait-for-network)
        # At login the network may not be up yet; the Slack check below would
        # fail and stop the bot. Wait up to 5 minutes for Slack to answer.
        echo "[$(date)] Login start: waiting for network..."
        for _ in $(seq 1 60); do
            curl -s -o /dev/null --max-time 5 https://slack.com/api/api.test && break
            sleep 5
        done
        ;;
    "") ;;
    *)
        echo "Unknown option: $1"
        echo "Usage: $0 [--enable-autostart | --disable-autostart]"
        exit 2
        ;;
esac

# ── 1. Python virtual environment ────────────────────────────────────────────
step "Checking Python virtual environment..."
if [ -d "$VENV" ]; then
    echo "  Virtual environment exists."
else
    echo "  Creating virtual environment..."
    python3 -m venv "$VENV"
fi
source "$VENV/bin/activate"

# ── 2. Install package ──────────────────────────────────────────────────────
# Reinstall only on first run or when the package metadata changed: the
# install is editable, so code changes are picked up by the restart below.
STAMP="$VENV/.cdl-bot-installed"
step "Checking cdl-bot package..."
if [ ! -f "$STAMP" ] || [ pyproject.toml -nt "$STAMP" ] || ! command -v cdl-bot &>/dev/null; then
    echo "  Installing (first run or pyproject.toml changed)..."
    pip install -e . --quiet
    touch "$STAMP"
fi
echo "  cdl-bot CLI installed."

# Verify CLI is available
if ! command -v cdl-bot &>/dev/null; then
    fail "cdl-bot CLI not found in PATH after install."
    echo "  Try: source venv/bin/activate && pip install -e ."
    exit 1
fi

# ── 3. Check .env file ─────────────────────────────────────────────────────
step "Checking credentials..."
if [ ! -f "$ENV_FILE" ]; then
    warn ".env file not found at $ENV_FILE"
    if [ -f "${ENV_FILE}.example" ]; then
        echo "  Creating from template..."
        cp "${ENV_FILE}.example" "$ENV_FILE"
    fi
    warn "Edit $ENV_FILE with your credentials:"
    echo ""
    echo "    nano $ENV_FILE"
    echo ""
    echo "  Required:"
    echo "    SLACK_BOT_TOKEN=xoxb-..."
    echo "    SLACK_APP_TOKEN=xapp-..."
    echo "    SLACK_ADMIN_USER_ID=U..."
    echo "    GITHUB_TOKEN=ghp_..."
    echo ""
    print_slack_setup
    exit 1
fi

# Check required vars are set (not empty)
MISSING=""
for var in SLACK_BOT_TOKEN SLACK_APP_TOKEN SLACK_ADMIN_USER_ID GITHUB_TOKEN; do
    val=$(grep "^${var}=" "$ENV_FILE" 2>/dev/null | cut -d= -f2-)
    if [ -z "$val" ]; then
        MISSING="$MISSING $var"
    fi
done
if [ -n "$MISSING" ]; then
    warn "Missing required variables in .env:$MISSING"
    echo "  Edit: nano $ENV_FILE"
    exit 1
fi
echo "  Credentials configured."

# ── 4. (Re)start the bot ──────────────────────────────────────────────────
# Restart rather than start: `cdl-bot start` does nothing when the bot is
# already running, which would leave old code running after an update.
step "Restarting bot..."
cdl-bot stop
cdl-bot start

if ! cdl-bot status | grep -q "running"; then
    fail "Bot failed to start. Last lines of the log:"
    tail -n 20 "$SCRIPT_DIR/.cdl-bot.log" 2>/dev/null || true
    echo ""
    print_slack_setup
    exit 1
fi
echo "  Bot process is running."

# ── 5. Check that the bot can sign in to Slack ──────────────────────────────
step "Checking Slack connection..."
# Pass the token through the environment, not the command line or source text.
PING_RESULT=$(SLACK_BOT_TOKEN="$(grep '^SLACK_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d "'\"")" \
    python3 -c "
import os
from slack_sdk import WebClient
try:
    result = WebClient(token=os.environ['SLACK_BOT_TOKEN']).auth_test()
    print('OK:' + result.get('user', 'unknown'))
except Exception as e:
    print('FAIL:' + str(e))
" 2>&1)

if echo "$PING_RESULT" | grep -q "^OK:"; then
    echo -e "  ${GREEN}Slack auth OK (bot user: ${PING_RESULT#OK:})${NC}"
    echo ""
    echo -e "${GREEN}CDL Bot is running.${NC} Rerun ./start-cdl-bot.sh any time to restart it."
    echo ""
    echo "  Other commands (after: source venv/bin/activate):"
    echo "    cdl-bot status   # Is it running?"
    echo "    cdl-bot logs     # Follow the log"
    echo "    cdl-bot stop     # Stop it"
else
    cdl-bot stop || true
    fail "Bot started but Slack authentication failed, so it was stopped."
    echo "  $PING_RESULT"
    echo ""
    print_slack_setup
    exit 1
fi
