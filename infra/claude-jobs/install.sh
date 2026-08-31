#!/usr/bin/env bash
# Install the claude-jobs scheduler onto this machine.
#
#   ./install.sh              install the runner, the CLI, the template unit
#                             and any job specs not already present
#   ./install.sh --force      overwrite job specs that already exist
#
# Installing does not schedule anything. Nothing runs until you say
#   claude-jobs install <name>
# which is deliberate: a fresh clone should never start firing timers.
set -euo pipefail

umask 077

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_DIR="$HOME/.local/lib/claude-jobs"
BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="$HOME/.config/claude-jobs"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"
STATE_DIR="$HOME/.local/state/claude-jobs"

FORCE=0
if [[ "${1:-}" == "--force" ]]; then
    FORCE=1
elif [[ $# -gt 0 ]]; then
    echo "Usage: $0 [--force]" >&2
    exit 2
fi

mkdir -p "$LIB_DIR" "$BIN_DIR" "$STATE_DIR" \
    "$CONFIG_DIR" "$CONFIG_DIR/prompts" "$CONFIG_DIR/validators" "$CONFIG_DIR/handlers" \
    "$SYSTEMD_USER_DIR"

install -m 700 "$SOURCE_DIR/bin/claude-job-run.sh" "$LIB_DIR/claude-job-run.sh"
install -m 700 "$SOURCE_DIR/bin/claude-jobs.sh" "$BIN_DIR/claude-jobs"
install -m 600 "$SOURCE_DIR/systemd/claude-job@.service" \
    "$SYSTEMD_USER_DIR/claude-job@.service"

for prompt in "$SOURCE_DIR"/prompts/*; do
    [[ -e "$prompt" ]] || continue
    install -m 600 "$prompt" "$CONFIG_DIR/prompts/$(basename "$prompt")"
done

for handler in "$SOURCE_DIR"/handlers/*; do
    [[ -e "$handler" ]] || continue
    install -m 700 "$handler" "$CONFIG_DIR/handlers/$(basename "$handler")"
done

for validator in "$SOURCE_DIR"/validators/*; do
    [[ -e "$validator" ]] || continue
    install -m 700 "$validator" "$CONFIG_DIR/validators/$(basename "$validator")"
done

# Specs are the one thing a host may legitimately have edited, so they are
# never clobbered without --force.
for spec in "$SOURCE_DIR"/jobs/*.job; do
    [[ -e "$spec" ]] || continue
    target="$CONFIG_DIR/$(basename "$spec")"
    if [[ -e "$target" && "$FORCE" != 1 ]]; then
        echo "kept existing spec: $target"
        continue
    fi
    install -m 600 "$spec" "$target"
    echo "installed spec: $target"
done

if [[ ! -e "$CONFIG_DIR/runtime.env" ]]; then
    cat >"$CONFIG_DIR/runtime.env" <<'EOF'
# Host-specific values for scheduled jobs. Never commit this file.
# Example:
# MARKET_REVIEW_CHAT_ID=
EOF
    chmod 600 "$CONFIG_DIR/runtime.env"
    echo "created $CONFIG_DIR/runtime.env  (fill in host-specific values)"
fi

systemctl --user daemon-reload

echo
echo "Installed. Nothing is scheduled yet."
echo "  claude-jobs list"
echo "  claude-jobs run <name> --dry-run"
echo "  claude-jobs install <name>     # creates and starts the timer"
