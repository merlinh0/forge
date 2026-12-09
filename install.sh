#!/bin/sh
# One-line installer for forge, and optionally the rest of the setup it was built with:
#   curl -LsSf https://raw.githubusercontent.com/merlinh0/forge/main/install.sh | sh
#   curl -LsSf https://raw.githubusercontent.com/merlinh0/forge/main/install.sh | sh -s -- --all
#
# Always: installs uv if needed, installs the `forge` command, creates a profile if there is none
# (from ~/.claude/CLAUDE.md when it exists), previews `forge sync` and applies it. A sync conflict
# (a file forge did not write) stops there with nothing overwritten: review it, then `forge sync --force`.
#   --bridge  also installs agent-bridge (parallel agents in Tern, driven from Claude or Telegram)
#   --voice   also sets up local transcription of Telegram voice notes (Homebrew: whisper-cpp, ffmpeg)
#   --all     both
# Set FORGE_SOURCE to install a tag or a local checkout.
set -eu

# Everything runs from main(), called on the last line, so a download cut short runs nothing.
main() {
  bridge=false
  voice=false
  for arg in "$@"; do
    case "$arg" in
    --bridge) bridge=true ;;
    --voice) voice=true ;;
    --all) bridge=true voice=true ;;
    *)
      echo "unknown option: $arg (expected --bridge, --voice or --all)" >&2
      exit 2
      ;;
    esac
  done
  if $voice && ! command -v brew >/dev/null 2>&1; then
    echo "--voice needs Homebrew (https://brew.sh); nothing was installed." >&2
    exit 1
  fi

  if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv (Python package manager)…"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    PATH="$HOME/.local/bin:$PATH"
    export PATH
  fi

  source="${FORGE_SOURCE:-git+https://github.com/merlinh0/forge}"
  echo "Installing forge from ${source}…"
  uv tool install --force "$source"
  PATH="$(uv tool dir --bin):$PATH"
  export PATH

  profile="${FORGE_PROFILE:-${XDG_CONFIG_HOME:-$HOME/.config}/forge/profile}"
  sync_flags=""
  if [ ! -e "$profile/forge.toml" ]; then
    if [ -f "$HOME/.claude/CLAUDE.md" ]; then
      forge init --import-claude
      # Its text is now the profile's context.md, so forge may replace it; the original goes to forge's backups.
      sync_flags="--force"
    else
      forge init
    fi
  fi
  forge sync --dry-run
  forge sync $sync_flags

  if $bridge; then
    echo
    curl -LsSf https://raw.githubusercontent.com/merlinh0/agent-bridge/main/install.sh | sh
    PATH="$(uv tool dir --bin):$PATH"
    export PATH
  fi
  if $voice; then
    echo
    brew install whisper-cpp ffmpeg
    if command -v agent-bridge >/dev/null 2>&1; then
      agent-bridge voice setup
    else
      echo "whisper-cpp and ffmpeg are installed; install agent-bridge (--bridge) to use them for voice notes."
    fi
  fi

  echo
  forge doctor || true
  echo
  echo "Done. Your profile is in $profile: edit it, then run \`forge sync\`."
}

main "$@"
