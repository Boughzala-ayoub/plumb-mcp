#!/usr/bin/env bash
# One-command installer for Plumb MCP on Linux (x86_64) and macOS (Apple Silicon). Windows: install.ps1.
#
#   curl -fsSL https://raw.githubusercontent.com/Boughzala-ayoub/plumb-mcp/main/install.sh | bash
#
# Env: PLUMB_DIR (default ~/plumb-mcp), PLUMB_BRANCH, PLUMB_REPO, and scripts/setup.sh's PLUMB_PYTHON, PLUMB_BLENDER
# and PLUMB_SKIP_DOCTOR.
set -euo pipefail

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

main() {
    local repo="${PLUMB_REPO:-https://github.com/Boughzala-ayoub/plumb-mcp.git}"
    local branch="${PLUMB_BRANCH:-main}" dest="${PLUMB_DIR:-$HOME/plumb-mcp}" exe env_flag="" env_json=""

    printf '\n=== Plumb MCP Installer ===\nTarget directory: %s\n' "$dest"
    command -v git >/dev/null || die "git is required (macOS: xcode-select --install, Debian/Ubuntu: sudo apt install git)"

    if [ -d "$dest/.git" ]; then
        echo "Existing Plumb checkout found; updating ($branch)..."
        git -C "$dest" fetch origin "$branch"
        git -C "$dest" checkout "$branch"
        git -C "$dest" pull --ff-only origin "$branch"
    elif [ -e "$dest" ]; then
        die "$dest already exists and is not a git repo (set PLUMB_DIR to choose another path)"
    else
        echo "Cloning $repo ..."
        git clone --depth 1 --branch "$branch" "$repo" "$dest"
    fi
    dest="$(cd "$dest" && pwd)"
    bash "$dest/scripts/setup.sh"

    exe="$dest/.venv/bin/plumb-mcp"
    # A Blender in a non-default place has to be named in the config: MCP clients start servers with a bare environment.
    local blender="${PLUMB_BLENDER:-}"
    if [ -z "$blender" ] && [ "$(uname -s)" = Linux ] && [ -n "${XDG_DATA_HOME:-}" ]; then
        blender="$XDG_DATA_HOME/plumb/blender/blender-5.2.5-linux-x64/blender"
    fi
    if [ -n "$blender" ]; then
        env_flag=" -e PLUMB_BLENDER=\"$blender\""
        env_json=",
      \"env\": { \"PLUMB_BLENDER\": \"$blender\" }"
    fi
    cat <<END

Plumb MCP is ready!

Connect Claude Code:
  claude mcp add plumb$env_flag -- "$exe"

Or add to Claude Desktop / Cursor mcpServers JSON:
{
  "mcpServers": {
    "plumb": {
      "command": "$exe"$env_json
    }
  }
}
END
}

# In a function, so bash has read the whole script before any command in it runs; </dev/null, so that none of them
# can eat the rest of a piped script.
main </dev/null
