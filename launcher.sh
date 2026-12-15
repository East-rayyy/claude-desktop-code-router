#!/bin/sh
# Claude Desktop Code worker launcher (added 2026-12-11; router mode and the proxy 2026-12-12).
# Claude Desktop starts this instead of the Code worker program. It execs the real program (claude.real beside
# it) with a changed environment. The original program file is untouched.
# Back to plain: delete this file and rename claude.real to claude.
#
# ~/.config/claude-code-account-router/setting selects the mode:
#   router (default, also when the file is missing)  model requests go to the local Code router (code-router),
#                                                   which picks the account for each request from a ranked list
#   A | direct                                      no change: the account Desktop is signed in as
#   B                                               fixed second account (the first version of this launcher)
# A per-pane file "sessions" there (lines "<host session id> A|B") overrides A/B for that pane.
# If the router does not answer, the worker runs plain (direct to the model service).
#
# In router mode the session sends its requests through the router's local proxy when that proxy is running
# (code-router proxy-env prints what a worker needs for it). The session then keeps Anthropic's own address,
# which is what lets Remote Control link, and only its model requests are diverted to the router. Without the
# proxy the request address itself is pointed at the router, and the session program answers that by refusing
# Remote Control.

setting_file="$HOME/.config/claude-code-account-router/setting"
state_dir="$HOME/.config/claude-code-account-router"
choice="router"
[ -r "$setting_file" ] && choice="$(tr -d ' \t\r\n' < "$setting_file")"
if [ -r "$state_dir/sessions" ] && [ -n "${CLAUDE_CODE_HOST_SESSION_ID:-}" ]; then
  per="$(awk -v id="$CLAUDE_CODE_HOST_SESSION_ID" '$1 == id { print $2; exit }' "$state_dir/sessions" 2>/dev/null)"
  { [ "$per" = "A" ] || [ "$per" = "B" ]; } && choice="$per"
fi
via_proxy="no"

if [ "$choice" = "router" ]; then
  router_url="$("$HOME/.local/bin/code-router" ensure 2>/dev/null)"
  case "$router_url" in
    http://127.0.0.1:*|http://localhost:*)
      proxy_env="$("$HOME/.local/bin/code-router" proxy-env 2>/dev/null)"
      case "$proxy_env" in
        HTTPS_PROXY=http://127.0.0.1:*|HTTPS_PROXY=http://localhost:*)
          while IFS= read -r line; do
            [ -n "$line" ] && export "$line"
          done <<EOF
$proxy_env
EOF
          via_proxy="yes"
          ;;
        *)
          ANTHROPIC_BASE_URL="$router_url"
          export ANTHROPIC_BASE_URL
          if [ -r "$HOME/.config/claude-code-router/access-key" ]; then
            ANTHROPIC_CUSTOM_HEADERS="X-Code-Router-Key: $(tr -d '\r\n' < "$HOME/.config/claude-code-router/access-key")${ANTHROPIC_CUSTOM_HEADERS:+
$ANTHROPIC_CUSTOM_HEADERS}"
            export ANTHROPIC_CUSTOM_HEADERS
          fi
          ;;
      esac
      ;;
  esac
fi

# B: a fixed second account. Its token and its account and organization ids live in
# ~/.config/claude-code-account-b/ (token, account_uuid, organization_uuid: one value per file).
if [ "$choice" = "B" ] && [ -r "$HOME/.config/claude-code-account-b/token" ]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '\r\n' < "$HOME/.config/claude-code-account-b/token")"
  CLAUDE_CODE_ACCOUNT_UUID="$(tr -d '\r\n' < "$HOME/.config/claude-code-account-b/account_uuid" 2>/dev/null)"
  CLAUDE_CODE_ORGANIZATION_UUID="$(tr -d '\r\n' < "$HOME/.config/claude-code-account-b/organization_uuid" 2>/dev/null)"
  export CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_ACCOUNT_UUID CLAUDE_CODE_ORGANIZATION_UUID
  unset CLAUDE_CODE_SDK_HAS_OAUTH_REFRESH CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH CLAUDE_CODE_SDK_HAS_SESSIONS_OAUTH_REFRESH CLAUDE_CODE_HOST_AUTH_ASK_AT_START
fi

# Diagnostic hook: while this file exists, workers send their requests to the address it holds.
probe_file="$state_dir/probe-base-url"
if [ -r "$probe_file" ]; then
  ANTHROPIC_BASE_URL="$(tr -d '\r\n' < "$probe_file")"
  export ANTHROPIC_BASE_URL
fi

# Check without starting a worker: CCD_LAUNCHER_DRY_RUN=1 <this script>
if [ -n "${CCD_LAUNCHER_DRY_RUN:-}" ]; then
  key_header="not set"
  [ -n "${ANTHROPIC_CUSTOM_HEADERS:-}" ] && key_header="set"
  echo "mode=$choice via_proxy=$via_proxy request_address=${ANTHROPIC_BASE_URL:-} router_key_header=$key_header"
  exit 0
fi

exec "$(dirname "$(readlink -f "$0")")/claude.real" "$@"
