#!/usr/bin/env bash
# Build the prompt for the nightly session-memory sweep.
#
# Reads the handover notes written since the last sweep (24h by default) and
# splices them into the prompt template in place of {digest}. Claude never
# gets a path into the session state directory: it sees the text only.
set -euo pipefail

prompt_file="${SESSION_SWEEP_PROMPT:-$HOME/.config/claude-jobs/prompts/session-memory-sweep.md}"
handover_dir="${AGENT_WIKI_SESSION_DIR:-$HOME/.local/state/agent-wiki/sessions}/handover"
window_hours="${SESSION_SWEEP_WINDOW_HOURS:-24}"
max_notes="${SESSION_SWEEP_MAX_NOTES:-12}"

digest=""
if [ -d "$handover_dir" ]; then
    mapfile -t notes < <(
        find "$handover_dir" -maxdepth 1 -name '*.md' ! -name 'latest.md' \
            -newermt "-${window_hours} hours" -printf '%T@\t%p\n' |
            sort -rn | head -n "$max_notes" | cut -f2-
    )
    for note in "${notes[@]}"; do
        [ -s "$note" ] || continue
        digest+="--- $(basename "$note")"$'\n'
        digest+="$(cat "$note")"$'\n\n'
    done
fi

if [ -z "$digest" ]; then
    digest="(no sessions recorded in the last ${window_hours} hours)"
fi

SESSION_SWEEP_DIGEST="$digest" python3 - "$prompt_file" <<'PY'
import os
import sys

template = open(sys.argv[1], encoding="utf-8").read()
sys.stdout.write(template.replace("{digest}", os.environ["SESSION_SWEEP_DIGEST"]))
PY
