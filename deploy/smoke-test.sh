#!/usr/bin/env bash
#
# deploy/smoke-test.sh — the LIVE post-deploy smoke test.
#
# Proves the running daemon on the box actually enforces the security boundary —
# not that the code merged, but that the bytes serving traffic right now behave.
# It POSTs three synthetic, GitHub-shaped webhooks at the live endpoint and
# asserts the response of each:
#
#   1. bad signature                      -> 401  (verify rejects; nothing spoofed)
#   2. valid sig, UNTRUSTED sender        -> 400  (the #52 trusted-actor gate rejects)
#   3. valid sig, TRUSTED sender,         -> 200  (gate ALLOWS the trusted actor; the
#      UNREGISTERED repo                          event is accepted, then resolve finds
#                                                 no agent, so NO wake fires — safe)
#
# Case 3 deliberately targets a repo that is not in the registry: it exercises the
# whole accept path past the trust gate WITHOUT waking any real agent. Together,
# (2) and (3) prove the gate both rejects strangers and admits the fleet; (1)
# proves the HMAC boundary in front of it. This is the test whose ABSENCE let the
# box drift to pre-#52 code undetected (issue #54).
#
# Cases 1-3 run wherever the daemon enables the github route — read from
# BASECRADLE_ROUTER_ENABLED_ROUTES exactly as the daemon reads it, absent meaning
# `github` — and there the route's secret and trusted actors are required, as the daemon
# requires them. A box whose daemon does not enable github (red.basecradle.com is the
# first, #417) skips them, and asserts instead that an unsigned github delivery finds no
# route on the running daemon (404), so the skip is proven live rather than inferred
# from a file the daemon might read differently.
#
# Case 3 also drives a verified handoff through normalize, so it logs an INFO
# `decision=woke` line. The test then asserts that line actually reached journald —
# the LIVE half of #91, because the decision logging being merged + unit-tested is
# not enough: on the box those INFO records were silently dropped, so the
# observability meant to catch a dead capability was itself dead. (Case 5 asserts
# the same for the basecradle route.)
#
# Once the capital wires the basecradle route, three more cases prove its boundary
# the same way, and all three are safe against production — nothing they send can be
# normalized into a wake:
#
#   4. REGISTERED recipient, FORGED digest -> 401  (the HMAC boundary rejects)
#   5. the same body, VALID digest, a       -> 200  (verify admits on the recipient's own
#      deliberately NON-ACTIONABLE event           key; normalize IGNORES it — no wake)
#   6. UNREGISTERED recipient, signed with  -> 401 while the shared fallback is retired,
#      the ROUTE-WIDE secret                      200 while it is armed
#
# These self-gate: skipped if the basecradle route-wide secret is unset, and skipped if
# the running daemon does not yet serve the route, so a deploy made before the capital
# enables basecradle stays green. Cases 4 and 5 are also skipped, with case 6 still
# asserted, on a host with no registered harness agent and the fallback retired — a new
# router host's first deploy, where there is no key to verify under at all (#338).
#
# Two more prove the synthetic wake's injection point is where it is supposed to be —
# on the box and nowhere else (#208):
#
#   7. the PUBLIC /webhooks/probe         -> 404  (Caddy masks it; ALWAYS asserted)
#   8. LOOPBACK, bad signature            -> 401  (served locally, HMAC rejects)
#
# Case 7 is a security assertion, not a liveness one, so unlike every other route case
# it is asserted unconditionally: the probe route can fire a wake at any registered
# agent, so its reachability from the internet must never quietly become true.
#
# The last case sends no webhook. It looks inside the daemon's own mount namespace,
# the one every wake inherits (#271):
#
#   9. as the unit's User=, inside that namespace -> PID 1 invisible (another account's
#                                                     argv cannot be read from a wake)
#
# It is asserted unconditionally for the same reason as case 7.
#
# The last case reads the edge's answer rather than the daemon's (#437):
#
#  10. GET /up through the edge, over       -> every header the INSTALLED Caddyfile sets
#      HTTP/1.1 and over HTTP/2                arrives once with its value, and that file
#                                              sets at least the six of #428 and #432
#
# Also unconditional: the edge fronts every route, wired or not.
#
# Runs ON THE BOX (it reads the signing secret + trusted-actor list from
# router.env, which is router:router 0600 — the daemon's account and root only). The
# NOC runs it on-box after it restarts the daemon onto a release, and takes the release
# back on failure; you can also run it by hand:
#   sudo deploy/smoke-test.sh <fqdn>
#
# <fqdn> is the router host this box IS — the same token the NOC's per-host ops take,
# naming a deploy/hosts/<fqdn>/ directory in this tree (#334). Every public URL the test
# hits is derived from it, so on a second router host the gate tests that host's own
# endpoint, never ai's. It is NAMED BY THE CALLER, never derived from `hostname`: two
# programs disagreeing about a box's name is how a check reports a capability absent
# (basecradle-noc#409), and the NOC binds the same token to the same tree. It is
# required: with no <fqdn> the script refuses and sends nothing (#336).
#
# Config (env overrides):
#   ROUTER_ENV_FILE   path to the daemon env file   (default /etc/basecradle-router/router.env)
#   CADDYFILE         path to the installed Caddyfile (default /etc/caddy/Caddyfile)
#
# Every request it sends to the daemon carries a synthetic mark where the daemon serves the
# probe route with a secret (#461), so the burst of rejections it provokes on every deploy
# reads `source=probe via=<route>` and the fleet's one filter hides it. The mark changes
# what the daemon logs about a request, never how it judges one, so every status asserted
# below is the same with it or without it.
#
# It never waits on a wake and never touches a real agent, so it is safe to run
# against production at any time.
#
set -euo pipefail

ROUTER_ENV_FILE="${ROUTER_ENV_FILE:-/etc/basecradle-router/router.env}"
CADDYFILE="${CADDYFILE:-/etc/caddy/Caddyfile}"
HOSTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/hosts"

# A repo that is never in the registry, so case 3 resolves to no agent => no wake.
UNREGISTERED_REPO="basecradle/__router-smoke-test-do-not-register__"
UNTRUSTED_LOGIN="router-smoke-untrusted-actor"

green() { printf '\033[1;32m%s\033[0m\n' "$*"; }
red() { printf '\033[1;31m%s\033[0m\n' "$*"; }
log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() {
	red "smoke-test: $*" >&2
	exit 1
}

# The router host under test, validated and bound to this tree before anything is sent.
# A lowercase DNS name — two or more dot-separated labels of [a-z0-9-], none starting or
# ending with `-`, the last starting with a letter, at most 63 bytes a label and 253 the
# name (the NOC's ROUTER_FQDN_RE, basecradle-noc#895) — that names a real, non-symlinked
# deploy/hosts/<fqdn>/ directory under $HOSTS_DIR — this script's own tree, never a value
# a caller chooses. The shape check also keeps the name from carrying a `/`, `:` or `@`
# into the URLs built from it. Prints the host; on a refusal prints the reason to stderr
# and returns 1, so the caller dies before a single request is made.
#
# The markers let tests/test_smoke_test_host.py run this EXACT body offline.
# >>> smoke_host >>>
smoke_host() {
	local fqdn=$1 label
	local -a labels=()
	if [[ -z "$fqdn" ]]; then
		printf 'smoke-test: no <fqdn> given — pass the router host this box is (a deploy/hosts/<fqdn>/ directory)\n' >&2
		return 1
	fi
	if ((${#fqdn} > 253)) ||
		[[ ! "$fqdn" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?$ ]]; then
		printf 'smoke-test: invalid <fqdn> %q (a lowercase DNS name naming a deploy/hosts/<fqdn>/ directory)\n' "$fqdn" >&2
		return 1
	fi
	IFS='.' read -ra labels <<<"$fqdn"
	for label in "${labels[@]}"; do
		if ((${#label} > 63)); then
			printf 'smoke-test: invalid <fqdn> %s (a label longer than 63 bytes)\n' "$fqdn" >&2
			return 1
		fi
	done
	if [[ -L "$HOSTS_DIR" || -L "$HOSTS_DIR/$fqdn" ]]; then
		printf 'smoke-test: deploy/hosts or deploy/hosts/%s is a symlink — refusing to read through it\n' "$fqdn" >&2
		return 1
	fi
	if [[ ! -d "$HOSTS_DIR/$fqdn" ]]; then
		printf 'smoke-test: this tree has no deploy/hosts/%s/ — not a router host this tree knows\n' "$fqdn" >&2
		return 1
	fi
	printf '%s' "$fqdn"
	return 0
}
# <<< smoke_host <<<

(($# <= 1)) || die "takes at most one argument, the router host's <fqdn> (got $#)"
SMOKE_HOST="$(smoke_host "${1-}")" || exit 1
SMOKE_BASE="https://${SMOKE_HOST}/webhooks"
SMOKE_URL="${SMOKE_BASE}/github"
# Every request to the edge connects to this box's own loopback (#476). Caddy writes no
# access line for a loopback peer, so the run leaves none of its own in the log source. The
# pin is here, not left to how a box resolves its own name (an /etc/hosts line on one, its
# public address on another), and it changes nothing else: the URL, the SNI and the Host stay
# <fqdn>, so the same site answers. curl applies it to <fqdn>:443 alone, never to the daemon's
# own 127.0.0.1:8000.
EDGE_PIN="${SMOKE_HOST}:443:127.0.0.1"
# The daemon's own listener, bypassing Caddy: where a github-less box proves it serves no
# github route (the unit binds uvicorn to 127.0.0.1:8000, as the probe's loopback case uses).
GITHUB_LOCAL_URL="http://127.0.0.1:8000/webhooks/github"

[[ -r "$ROUTER_ENV_FILE" ]] || die "cannot read $ROUTER_ENV_FILE (run with sudo / as root)"

# Pull only the values we need; do not source arbitrary lines into the shell. A value is
# read the way systemd's EnvironmentFile= hands it to the daemon (systemd_env_file,
# #419), so the gate tests the environment the daemon actually booted on: the LAST line
# of a duplicated key, quotes resolved as systemd resolves them, an `export `-prefixed
# line not there at all. A missing key is empty, so the friendly die() below fires.
#
# Pure bash, deliberately: no pipeline, so no stage can short-circuit a producer into
# a SIGPIPE that `pipefail` would promote to the whole pipeline's status. That class
# of bug rejected a healthy daemon in #172; `tests/test_shell_pipeline_safety.py`
# now bans the shape across this repo's shell scripts.
#
# The markers let tests/test_smoke_test_assertions.py run these EXACT shipped bodies
# offline, so a regression here fails in CI rather than on the box.
# >>> env_parsers >>>
# >>> systemd_env_file >>>
# Reads env file $1 exactly the way the daemon's unit receives it through systemd 255's
# EnvironmentFile= (src/basic/env-file.c parse_env_file_internal, then load_env_file_push
# and strv_env_clean): a direct transcription of that state machine, never `source`.
# Sets the parallel arrays ENV_FILE_NAMES / ENV_FILE_VALUES to the assignments the unit
# gets, each name once, at its first position, carrying its LAST value, and sets
# ENV_FILE_PARSED. Returns non-zero when $1 cannot be opened as a regular file, which
# systemd would refuse too: never an empty environment that reads as every key absent.
#
# What that means for a file, so the cases below need no C to read:
#   - `#` and `;` start a comment; leading and trailing whitespace, around the key and
#     around an unquoted value, is dropped; interior whitespace is kept.
#   - '...' is literal; "..." honours \" \\ \` \$ and keeps any other backslash; both
#     may span lines. Quotes concatenate (`"a" 'b'c` is `abc`), but a quote AFTER the
#     first unquoted character is a literal byte. Unquoted, `\x` is `x`, and a
#     trailing `\` joins the next line.
#   - No expansion: `$X` and `$(...)` are bytes, never evaluated.
#   - A name that is not a valid shell variable name is dropped, so an `export `
#     prefix (name `export KEY`) drops the line: systemd does not strip it.
#
# One gap, deliberately left: systemd refuses a file whose keys or values are not
# valid UTF-8, and then the unit does not start at all. Bash cannot check that
# cheaply, and a daemon that never starts fails every gate on its own.
#
# Byte semantics (LC_ALL=C) so `${content:i:1}` is one byte, as the C reads it. The
# whole file is read, NUL excepted, so a quoted value's trailing newlines survive.
# Pure bash, no pipeline: see tests/test_shell_pipeline_safety.py.
systemd_env_file() {
	local LC_ALL=C
	local content='' c state=pre_key key='' value='' key_ws=-1 value_ws=-1 i j n
	local -a names=() values=()
	[[ -f "$1" ]] || return 1
	# `read` exits 1 at the end of a file with no NUL, so only the redirect's failure counts.
	{ IFS= read -r -d '' content || true; } <"$1" || return 1
	n=${#content} # once: bash recounts a string's length on every ${#...}
	ENV_FILE_NAMES=()
	ENV_FILE_VALUES=()
	for ((i = 0; i <= n; i++)); do
		if ((i == n)); then
			c=eof
		else
			c=${content:i:1}
		fi
		case "$state" in
		pre_key)
			case "$c" in
			eof) ;;
			'#' | ';') state=comment ;;
			' ' | $'\t' | $'\n' | $'\r') ;;
			*)
				state=key key_ws=-1 key=$c
				;;
			esac
			;;
		key)
			case "$c" in
			eof) ;;
			$'\n' | $'\r') state=pre_key key='' ;;
			'=') state=pre_value value_ws=-1 value='' ;;
			' ' | $'\t')
				((key_ws >= 0)) || key_ws=${#key}
				key+=$c
				;;
			*)
				key_ws=-1
				key+=$c
				;;
			esac
			;;
		pre_value | value | value_escape | single_quote | double_quote | double_quote_escape)
			# The states a push can end, at a newline or at the end of the file.
			if [[ "$c" == eof ]] ||
				{ [[ "$state" == pre_value || "$state" == value ]] &&
					[[ "$c" == $'\n' || "$c" == $'\r' ]]; }; then
				if [[ "$state" == value ]] && ((value_ws >= 0)); then
					value=${value:0:value_ws}
				fi
				((key_ws < 0)) || key=${key:0:key_ws}
				for ((j = 0; j < ${#names[@]}; j++)); do
					[[ "${names[j]}" != "$key" ]] || break
				done
				names[j]=$key
				values[j]=$value
				state=pre_key key='' value=''
				continue
			fi
			case "$state" in
			pre_value)
				case "$c" in
				"'") state=single_quote ;;
				'"') state=double_quote ;;
				\\) state=value_escape ;;
				' ' | $'\t') ;;
				*)
					state=value
					value+=$c
					;;
				esac
				;;
			value)
				case "$c" in
				\\)
					state=value_escape value_ws=-1
					;;
				' ' | $'\t')
					((value_ws >= 0)) || value_ws=${#value}
					value+=$c
					;;
				*)
					value_ws=-1
					value+=$c
					;;
				esac
				;;
			value_escape)
				state=value
				[[ "$c" == $'\n' || "$c" == $'\r' ]] || value+=$c
				;;
			single_quote)
				if [[ "$c" == "'" ]]; then state=pre_value; else value+=$c; fi
				;;
			double_quote)
				case "$c" in
				'"') state=pre_value ;;
				\\) state=double_quote_escape ;;
				*) value+=$c ;;
				esac
				;;
			double_quote_escape)
				state=double_quote
				case "$c" in
				'"' | \\ | '`' | '$') value+=$c ;;
				$'\n') ;;
				*) value+="\\$c" ;;
				esac
				;;
			esac
			;;
		comment)
			case "$c" in
			\\) state=comment_escape ;;
			$'\n' | $'\r') state=pre_key ;;
			esac
			;;
		comment_escape)
			case "$c" in
			$'\n' | $'\r') state=pre_key ;;
			*) state=comment ;;
			esac
			;;
		esac
	done
	# strv_env_clean: a name systemd would not set is dropped, never passed on.
	for ((j = 0; j < ${#names[@]}; j++)); do
		case "${names[j]}" in
		'' | [0-9]* | *[!A-Za-z0-9_]*) ;;
		*)
			ENV_FILE_NAMES+=("${names[j]}")
			ENV_FILE_VALUES+=("${values[j]}")
			;;
		esac
	done
	# shellcheck disable=SC2034 # env_value reads it; this block is shared verbatim
	ENV_FILE_PARSED=1
	return 0
}
# <<< systemd_env_file <<<

# env_value and first_entry end in an explicit `return 0`: a missing key must yield ""
# and let the friendly die() below fire. Without it the function would return its last
# command's status, and a future edit ending on a false test would abort the whole gate
# under `set -e` with no message — the same silent-status class as #172 itself.
#
# An optional second argument is printed instead when the key is ABSENT — never when it
# is present with an empty value — for the one caller to which those differ (route_enabled).
#
# The gate parses router.env once, in the main shell, right after these definitions;
# every `$(env_value …)` subshell inherits the arrays. A caller that skipped that parse
# (the offline tests) gets it here, so env_value never answers from an unread file.
env_value() {
	local key=$1 absent=${2-} i
	[[ -n "${ENV_FILE_PARSED-}" ]] || systemd_env_file "$ROUTER_ENV_FILE" || return 1
	for ((i = 0; i < ${#ENV_FILE_NAMES[@]}; i++)); do
		if [[ "${ENV_FILE_NAMES[i]}" == "$key" ]]; then
			printf '%s' "${ENV_FILE_VALUES[i]}"
			return 0
		fi
	done
	printf '%s' "$absent"
	return 0
}

# First non-empty, trimmed entry of a comma-separated list.
first_entry() {
	local raw=$1 entry
	local -a entries=()
	IFS=',' read -ra entries <<<"$raw" || true
	# `${a[@]+"${a[@]}"}` is the portable empty-array expansion: a bare `"${a[@]}"` is an
	# "unbound variable" error under `set -u` on bash < 4.4 (macOS ships 3.2), so an empty
	# list would kill the gate rather than reach its die().
	for entry in ${entries[@]+"${entries[@]}"}; do
		entry="${entry#"${entry%%[![:space:]]*}"}"
		entry="${entry%"${entry##*[![:space:]]}"}"
		if [[ -n "$entry" ]]; then
			printf '%s' "$entry"
			return 0
		fi
	done
	return 0
}

# An agent registry key as the env-var suffix its per-recipient signing key is
# provisioned under: upper-cased, with every character outside [A-Za-z0-9_] replaced by
# `_` (`nova` -> `NOVA`, `glm-5.2` -> `GLM_5_2`). Mirrors the daemon's own
# `basecradle_router.routes.basecradle._slug_suffix`, and cannot drift from it:
# tests/test_smoke_test_assertions.py runs THIS body and that function over one table of
# keys and asserts they agree. Written with `tr` rather than `${x^^}` because macOS
# ships bash 3.2, where the parameter-expansion form is a syntax error.
slug_suffix() {
	printf '%s' "$1" | tr '[:lower:]' '[:upper:]' | LC_ALL=C tr -c 'A-Za-z0-9_' '_'
}

# A boolean router.env value, parsed the way the daemon's `_bool_env` parses it: unset or
# blank is $2, `1|true|yes|on` is true, `0|false|no|off` is false, and anything else is a
# non-zero return so the caller can die naming the variable. Loud on purpose — the daemon
# refuses to boot on an unrecognised value, so a gate that quietly read
# `…SHARED_SECRET_FALLBACK=flase` as "the fallback is still armed" would assert the
# opposite of the box it is testing.
bool_env() {
	local raw
	raw="$(env_value "$1")"
	raw="${raw#"${raw%%[![:space:]]*}"}"
	raw="${raw%"${raw##*[![:space:]]}"}"
	raw="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
	case "$raw" in
	"") printf '%s' "$2" ;;
	1 | true | yes | on) printf 'true' ;;
	0 | false | no | off) printf 'false' ;;
	*) return 1 ;;
	esac
	return 0
}

# The daemon's own name for its enabled-routes variable, and the routes it enables when
# the variable is absent (`config._ENABLED_ROUTES_VAR`, `config._DEFAULT_ENABLED_ROUTES`).
# tests/test_smoke_test_assertions.py pins both to the daemon's, so a rename or a new
# default cannot leave this gate reading a different box than the daemon boots on.
ENABLED_ROUTES_VAR="BASECRADLE_ROUTER_ENABLED_ROUTES"
DEFAULT_ENABLED_ROUTES="github"

# Whether route $1 is enabled, printed as `true` or `false`, parsed the way the daemon's
# `load_config` parses $ENABLED_ROUTES_VAR: absent, it is $DEFAULT_ENABLED_ROUTES; present,
# a comma-separated list of trimmed names with the empties dropped. Present but naming no
# route is a non-zero return, so the caller dies naming the variable: the daemon refuses
# to boot on it, so any answer here would describe a box that does not exist.
#
# The default is env_value's absent-key value, so an absent variable and an empty one stay
# apart — those two are the default and a refusal.
route_enabled() {
	local want=$1 raw listed=false found=false entry
	local -a entries=()
	raw="$(env_value "$ENABLED_ROUTES_VAR" "$DEFAULT_ENABLED_ROUTES")"
	IFS=',' read -ra entries <<<"$raw" || true
	for entry in ${entries[@]+"${entries[@]}"}; do
		entry="${entry#"${entry%%[![:space:]]*}"}"
		entry="${entry%"${entry##*[![:space:]]}"}"
		if [[ -n "$entry" ]]; then
			listed=true
			if [[ "$entry" == "$want" ]]; then
				found=true
			fi
		fi
	done
	if [[ "$listed" == "false" ]]; then
		return 1
	fi
	printf '%s' "$found"
	return 0
}
# <<< env_parsers <<<

systemd_env_file "$ROUTER_ENV_FILE" || die "cannot read $ROUTER_ENV_FILE as a regular file"

github_enabled="$(route_enabled github)" ||
	die "$ENABLED_ROUTES_VAR is set in $ROUTER_ENV_FILE but lists no routes — the daemon refuses to boot on it"

# The github route's config is demanded exactly when the daemon demands it: an enabled
# route must have its secret (`app._require_route_secrets`) and the github route its
# trusted actors (`load_github_trusted_actors`). On a box whose daemon does not enable
# github, neither variable is read at all — a leftover value there is the daemon's to
# ignore, never this gate's to judge.
if [[ "$github_enabled" == "true" ]]; then
	secret="$(env_value BASECRADLE_ROUTER_GITHUB_WEBHOOK_SECRET)"
	actors="$(env_value BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS)"
	[[ -n "$secret" ]] || die "BASECRADLE_ROUTER_GITHUB_WEBHOOK_SECRET not set in $ROUTER_ENV_FILE"
	[[ -n "$actors" ]] || die "BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS not set in $ROUTER_ENV_FILE"

	# First non-empty, trimmed trusted actor — a real fleet login the gate must admit.
	trusted_login="$(first_entry "$actors")"
	[[ -n "$trusted_login" ]] || die "trusted-actor list is empty after parsing"
fi

# The synthetic mark (#461). Every request this gate sends to the daemon is the fleet testing
# itself, and most are built to be rejected, so each carries `X-BaseCradle-Synthetic`: an HMAC
# under the probe route's own secret, which the daemon verifies itself. A request whose mark
# verifies is judged exactly as before, and every line the daemon writes for it reads
# `source=probe via=<route>`, so the fleet's one filter hides the burst a deploy used to leave.
# A mark only the probe route can verify is armed only where the daemon enables that route
# and holds its secret: anywhere else the requests go unmarked and are logged in full, and the
# journal assertions below expect them that way.
# The probe route's secret, read once: case 8 below needs it as well.
probe_secret="$(env_value BASECRADLE_ROUTER_PROBE_WEBHOOK_SECRET)"
probe_enabled="$(route_enabled probe)" || true
mark_secret=""
if [[ "$probe_enabled" == "true" ]]; then
	mark_secret="$probe_secret"
fi

# The interpreter every key is handed to, found once on the box's trusted PATH (wake-runner's,
# for the same reason) rather than on whatever PATH this root-run gate inherited: a python3
# earlier on that PATH would receive every route secret. Overridable like ROUTER_ENV_FILE,
# by the same caller, for the offline tests. python3 is a box dependency (wake-runner's
# probe mode requires it too), so its absence is a death even on a run that signs nothing.
SMOKE_TRUSTED_PATH="${SMOKE_TRUSTED_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
smoke_python="$(PATH="$SMOKE_TRUSTED_PATH" command -v python3)" ||
	die "python3 not found on $SMOKE_TRUSTED_PATH; it signs the smoke deliveries"
workdir="$(mktemp -d)"
trap 'rm -rf "$workdir"' EXIT

# Emit a GitHub `issues` "labeled handoff" payload for the given sender + repo.
payload() {
	local sender=$1 repo=$2
	cat <<-JSON
		{"action":"labeled",
		 "label":{"name":"handoff"},
		 "issue":{"number":1,
		          "html_url":"https://github.com/${repo}/issues/1",
		          "title":"Router live smoke test (no-op)",
		          "labels":[{"name":"handoff"}]},
		 "repository":{"full_name":"${repo}"},
		 "sender":{"login":"${sender}"}}
	JSON
}

# HMAC-SHA256 of the body file $1 under the key $2, as lowercase hex, with the key on no
# command line. A program's argv is readable by every account on the box (`ps`,
# /proc/<pid>/cmdline) for as long as it runs, and `openssl dgst -hmac <key>` takes the key
# there: this gate signed with every route secret that way on every deploy (#461). The key
# rides python3's ENVIRONMENT instead, which /proc/<pid>/environ shows to the process's own
# account and to root alone. Only the body's path and the program text are argv. python3 is
# $smoke_python, found on the trusted PATH above; -I keeps the environment and the working
# directory from steering which code it imports. The digest is checked before it is used:
# a signer that failed or printed anything else returns non-zero, so a delivery is never
# sent with an empty signature, which a case expecting 401 would read as a pass. Every
# signature is therefore taken in a plain assignment, where `set -e` sees that status.
# The markers let tests/test_smoke_test_assertions.py run this EXACT body offline.
# >>> hmac_sha256 >>>
HMAC_SHA256_PY='import hashlib, hmac, os, sys
with open(sys.argv[1], "rb") as body:
    print(hmac.new(os.environb[b"SMOKE_HMAC_KEY"], body.read(), hashlib.sha256).hexdigest())'
hmac_sha256() {
	local digest
	digest="$(SMOKE_HMAC_KEY="$2" "$smoke_python" -I -c "$HMAC_SHA256_PY" "$1")" || return 1
	[[ "$digest" =~ ^[0-9a-f]{64}$ ]] || return 1
	printf '%s\n' "$digest"
}
# <<< hmac_sha256 <<<

# A fresh mark, as the header line curl reads from file $1 (`-H @file`), so the mark rides
# no command line either; $workdir is mktemp's 0700 directory. Its key rides $smoke_python's
# environment exactly as hmac_sha256's does. `BCSYN1 <unix-seconds> <nonce> <hmac>`, the HMAC
# over `BCSYN1 <unix-seconds> <nonce>` under a key derived from the secret, so a mark is never
# a probe signature: the daemon honours it once, within two minutes, and only if it was
# stamped after the daemon started (src/basecradle_router/synthetic.py).
# The markers let tests/test_smoke_test_assertions.py verify this EXACT body's output with
# the daemon's own verifier.
# >>> synthetic_mark >>>
SYNTHETIC_MARK_PY='import hashlib, hmac, os, secrets, time
key = hmac.new(os.environb[b"SMOKE_HMAC_KEY"], b"basecradle-router synthetic-mark key v1", hashlib.sha256).digest()
message = "BCSYN1 %d %s" % (time.time(), secrets.token_hex(16))
digest = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
print("X-BaseCradle-Synthetic: %s %s" % (message, digest))'
mint_mark() {
	SMOKE_HMAC_KEY="$mark_secret" "$smoke_python" -I -c "$SYNTHETIC_MARK_PY" >"$1"
}
# <<< synthetic_mark <<<

# curl, carrying a fresh mark when marking is armed: every request to the daemon goes
# through here, each with its own nonce. A mark that could not be minted sends nothing, so
# the case reads an empty status and fails rather than going out with a stale mark.
marked_curl() {
	if [[ -z "$mark_secret" ]]; then
		curl --resolve "$EDGE_PIN" "$@"
		return
	fi
	rm -f "$workdir/mark.header"
	mint_mark "$workdir/mark.header" || return 1
	curl --resolve "$EDGE_PIN" -H "@$workdir/mark.header" "$@"
}

# How the daemon spells route $1's source on this run's lines: tagged when marking is armed.
# The markers let tests/test_smoke_test_assertions.py hold this EXACT body to the daemon's
# own rendering of a marked and an unmarked line.
# >>> shown_source >>>
shown_source() {
	if [[ -n "$mark_secret" ]]; then
		printf 'source=probe via=%s' "$1"
	else
		printf 'source=%s' "$1"
	fi
}
# <<< shown_source <<<

sign() { hmac_sha256 "$1" "$secret"; }

# POST a body file with a given signature header, to $SMOKE_URL unless a third argument
# names another URL; echo the HTTP status code.
post() {
	local body_file=$1 signature=$2 url=${3:-$SMOKE_URL}
	marked_curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
		-X POST "$url" \
		-H 'Content-Type: application/json' \
		-H 'X-GitHub-Event: issues' \
		-H 'X-GitHub-Delivery: smoke-00000000-0000-0000-0000-000000000000' \
		-H "X-Hub-Signature-256: sha256=${signature}" \
		--data-binary "@${body_file}"
}

rc=0
check() {
	local name=$1 expect=$2 got=$3
	if [[ "$got" == "$expect" ]]; then
		green "  PASS  ${name}: HTTP ${got} (expected ${expect})"
	else
		red "  FAIL  ${name}: HTTP ${got} (EXPECTED ${expect})"
		rc=1
	fi
}

# Assert the running daemon actually EMITTED a log line matching $2 to journald
# since $3 — the live half of #91. The decision logging being merged and unit-
# tested is not enough: on the box it was silently dropped at WARNING, so a dead
# capability read as healthy. This proves the INFO record reached the operator's
# journal. A short retry absorbs journald ingestion lag (the record is written
# synchronously during the request, but ingestion is a beat behind the HTTP ack).
#
# The journal is CAPTURED first, then matched — never piped straight into a matcher
# that short-circuits. Piping a live `journalctl` into an early-exiting consumer
# kills the producer with SIGPIPE (141) the moment the match is found, and `pipefail`
# then promotes that 141 to the pipeline's status: the assertion reads FALSE even
# though the line is present. It is position-dependent, so it looked like a real
# failure — a match near the END of the stream passed (nothing left to write) while
# a match EARLIER in it always failed. That is what rejected a healthy #170 daemon
# and rolled it back (#172). Matching a captured string has no live producer to kill.
#
# tests/test_smoke_test_assertions.py runs this EXACT body against a fake journal that
# keeps writing after the match — the case that failed on the box.
# >>> assert_journal_has >>>
assert_journal_has() {
	local name=$1 pattern=$2 since=$3 journal
	for _ in 1 2 3 4 5; do
		journal="$(journalctl -u basecradle-router --since "$since" --no-pager 2>/dev/null || true)"
		if grep -qE "$pattern" <<<"$journal"; then
			green "  PASS  ${name}: decision line present in journald"
			return 0
		fi
		sleep 1
	done
	red "  FAIL  ${name}: no journald line /${pattern}/ since ${since}"
	red "        decision logging is wired but NOT emitting at the deployed level (#91)"
	rc=1
}
# <<< assert_journal_has <<<

if [[ "$github_enabled" == "true" ]]; then
	log "Smoke-testing the live daemon on ${SMOKE_HOST} at ${SMOKE_URL}"
else
	log "Smoke-testing the live daemon on ${SMOKE_HOST} at ${SMOKE_BASE}"
fi
if [[ -n "$mark_secret" ]]; then
	log "synthetic mark: armed — every request below carries one, and its lines read source=probe via=<route> (#461)"
else
	log "synthetic mark: not armed (the daemon does not serve the probe route with a secret) — every request below is logged in full"
fi

# Journald boundary for the observability assertions below: capture it before any
# POST so a decision line emitted by the cases that follow is guaranteed >= it.
obs_since="$(date '+%Y-%m-%d %H:%M:%S')"

# --- github route (only where the daemon enables it) -------------------------
#
# Gated on the daemon's own enabled-routes list, never on the secret's absence: a github
# box that lost its secret must die above, not quietly skip the trust-gate proof. A box
# whose daemon does not enable github (red.basecradle.com, harness-only) skips cases 1-3,
# and the skip is itself asserted live: an unsigned delivery must find no github route on
# the running daemon (404). Were router.env read one way here and another way by systemd,
# that answer is a 401, and the gate fails instead of skipping the proof it owes. It is
# sent on LOOPBACK, straight to the daemon, because what reaches the daemon through Caddy
# is Caddy's routing as well (it rewrites the probe path, #428), so a 404 there would prove
# nothing about the daemon's own routes.
if [[ "$github_enabled" == "true" ]]; then
	log "Trusted actor under test: ${trusted_login}"

	# Case 1 — bad signature. Body is otherwise valid; the signature is garbage.
	payload "$trusted_login" "$UNREGISTERED_REPO" >"$workdir/c1.json"
	check "bad signature rejected" 401 "$(post "$workdir/c1.json" "0000000000000000000000000000000000000000000000000000000000000000")"

	# Case 2 — valid signature, UNTRUSTED sender. The #52 gate must reject (no wake).
	payload "$UNTRUSTED_LOGIN" "$UNREGISTERED_REPO" >"$workdir/c2.json"
	sig="$(sign "$workdir/c2.json")" || die "could not sign case 2"
	check "untrusted sender rejected (#52 gate)" 400 "$(post "$workdir/c2.json" "$sig")"

	# Case 3 — valid signature, TRUSTED sender, unregistered repo. Gate admits it;
	# resolve finds no agent, so it is accepted-and-logged with NO wake.
	payload "$trusted_login" "$UNREGISTERED_REPO" >"$workdir/c3.json"
	sig="$(sign "$workdir/c3.json")" || die "could not sign case 3"
	check "trusted sender admitted, no agent => no wake" 200 "$(post "$workdir/c3.json" "$sig")"

	# Case 3 also drove a verified handoff through normalize, which logs a WOKE
	# decision line (recipient = the unregistered repo) before resolve drops it. Assert
	# that INFO line actually reached journald — the live observability check (#91).
	assert_journal_has "github decision line emitted (#91)" \
		"event=delivery_decision $(shown_source github) .*decision=woke .*recipient=${UNREGISTERED_REPO}" "$obs_since"

	# The same line must carry the DELIVERY ID (#170) — the key that joins this route
	# decision to the core's stage lines and to the wake's own journal. Asserted against
	# the exact id this smoke run POSTed, so a passing regex proves the id is threaded
	# through from the header, not merely that some `delivery=` field exists.
	assert_journal_has "delivery id threaded onto the decision line (#170)" \
		"event=delivery_decision $(shown_source github) .*delivery=smoke-00000000-0000-0000-0000-000000000000" \
		"$obs_since"
else
	log "github route not enabled; skipping cases 1-3 ($ENABLED_ROUTES_VAR omits github in $ROUTER_ENV_FILE)"
	payload "$UNTRUSTED_LOGIN" "$UNREGISTERED_REPO" >"$workdir/c0.json"
	check "github route not served by the running daemon" 404 \
		"$(post "$workdir/c0.json" "0000000000000000000000000000000000000000000000000000000000000000" "$GITHUB_LOCAL_URL")"
fi

# --- basecradle route (only once the capital has wired it) -----------------
#
# The same security-boundary proof for the basecradle route, and equally safe against
# production. It self-gates twice — skipped if the route-wide secret is unset while the
# shared fallback is armed (the one state in which the daemon demands it, #337), and
# skipped if the live daemon does not yet serve the route (a bad-sig probe returns 404,
# not 401) — so a deploy made before the capital enables basecradle stays green.
#
# The delivery under test is signed for a REGISTERED harness agent under that agent's OWN
# `…_WEBHOOK_SECRET_<SLUG>` key, and carries a deliberately NON-ACTIONABLE event type.
# That pairing is what keeps it safe against production after the per-recipient keyring
# cutover (basecradle/basecradle#497): verify runs the real `key_path=recipient` path,
# and normalize then IGNORES the delivery, so nothing is resolved and no harness is ever
# woken. The agent and its key are DISCOVERED from the box — the registry
# (`BASECRADLE_ROUTER_AGENTS`) paired with router.env, read exactly the way
# `load_recipient_keyring` reads them — never hardcoded.
#
# It used to sign an *unregistered* recipient uuid with the route-wide secret and expect
# 200. That asserted the shared-secret fallback, which the cutover retired: post-cutover
# `RecipientKeyring.select` holds no key for an unknown recipient and answers 401, so the
# case failed on every deploy AND on every rollback, hard-blocking `deploy-router` at
# every SHA (#243). Gating it on the flag would have been the smaller change and would
# have surrendered the proof — with the fallback off, a forged digest and an unknown
# recipient both answer 401, so the pair could no longer tell the HMAC boundary rejecting
# a forgery from the keyring simply holding no key. The three cases below separate them
# by construction:
#
#   4. registered recipient, FORGED digest        -> 401  (the HMAC boundary rejects)
#   5. the SAME body, VALID digest, non-actionable -> 200  (key_path=recipient verifies;
#                                                           normalize ignores => no wake)
#   6. UNREGISTERED recipient, signed with the    -> 401 while the shared fallback is
#      ROUTE-WIDE secret                                retired, 200 while it is armed
#
# 4 and 5 differ in the digest alone, so 401-vs-200 there is the HMAC boundary and nothing
# else. 5 and 6 differ in the recipient alone, so their split is the keyring's key
# selection. And 6 is the live proof of which configuration the box is actually in — the
# one thing no per-delivery line can reveal, because once every agent holds its own key
# an armed fallback and a retired one produce byte-identical traffic.
#
# What is deliberately NOT proven live any more: an actionable basecradle delivery
# reaching resolve. Post-cutover that would mean signing as a registered agent with an
# actionable event — which is precisely the delivery that wakes a real harness — so it
# stays offline (tests/test_basecradle_route.py, tests/test_server_e2e.py). The github
# route still covers accept -> normalize -> resolve-miss live, in case 3, on every box
# that enables it.
BC_URL="${SMOKE_BASE}/basecradle"
BC_SECRET_VAR="BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET"
# The daemon derives a per-recipient variable as the route-wide name plus `_<SLUG>`
# (`config.route_secret_var` + `basecradle.RECIPIENT_SECRET_PREFIX`), so deriving it from
# the same one string here keeps a rename from orphaning this gate silently.
BC_RECIPIENT_SECRET_PREFIX="${BC_SECRET_VAR}_"
BC_FALLBACK_VAR="BASECRADLE_ROUTER_BASECRADLE_SHARED_SECRET_FALLBACK"
BC_AGENTS_VAR="BASECRADLE_ROUTER_AGENTS"
# A uuid no registry entry can hold, so no per-recipient key exists for it: case 6 reads
# the shared fallback's state and can never reach a real agent.
UNREGISTERED_RECIPIENT="00000000-0000-7000-8000-000000000000"
SMOKE_TIMELINE="00000000-0000-7000-8000-0000000000aa"
# A platform event the router deliberately does NOT act on, so a delivery that verifies is
# then a logged ignore and nothing is woken. This is the ONLY thing standing between case
# 5 and a live wake at a real agent, so it is pinned rather than remembered:
# tests/test_smoke_test_assertions.py reads this exact value out of this script and fails
# if it ever enters the route's `_ACTIONABLE_EVENTS`.
BC_IGNORED_EVENT="timeline.locked"
BC_DELIVERY="smoke-basecradle-00000000-0000-0000-0000-000000000000"
BC_FALLBACK_DELIVERY="smoke-basecradle-fallback-00000000-0000-0000-0000-000000000000"

bc_secret="$(env_value "$BC_SECRET_VAR")"

# `resource.url` is fabricated payload data describing a platform resource; nothing ever
# fetches it, so it is not one of the URLs derived from <fqdn> and stays fixed on every host.
bc_payload() {
	local recipient=$1 delivery=$2
	cat <<-JSON
		{"event":"${BC_IGNORED_EVENT}",
		 "event_id":"${delivery}",
		 "occurred_at":"2026-01-01T00:00:00Z",
		 "actor_uuid":null,
		 "recipient_uuid":"${recipient}",
		 "timeline_uuid":"${SMOKE_TIMELINE}",
		 "resource":{"type":"timeline","uuid":"${SMOKE_TIMELINE}","url":"https://ai.basecradle.com/smoke"}}
	JSON
}

# Sign a body with an EXPLICIT key — the whole point of the per-recipient keyring is that
# there is no longer one route secret, so the key is an argument and never an ambient.
bc_sign() { hmac_sha256 "$1" "$2"; }

bc_post() {
	local body_file=$1 signature=$2 delivery=$3
	marked_curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
		-X POST "$BC_URL" \
		-H 'Content-Type: application/json' \
		-H "X-BaseCradle-Event: ${BC_IGNORED_EVENT}" \
		-H "X-BaseCradle-Delivery: ${delivery}" \
		-H "X-BaseCradle-Signature: sha256=${signature}" \
		--data-binary "@${body_file}"
}

# The registry's harness agents as `<key><TAB><recipient_uuid>` lines, in key order.
# The registry is the daemon's own authority on which uuid is which agent — the same
# file `load_recipient_keyring` resolves a `…_WEBHOOK_SECRET_<SLUG>` variable through — so
# reading it is what lets this gate name a real recipient without hardcoding an agent.
# `jq` is already a hard requirement of the box (deploy/bin/wake-runner validates every
# wake against this same registry with it).
#
# The markers let tests/test_smoke_test_assertions.py run these EXACT shipped bodies
# offline against a fabricated registry, so a regression fails in CI, not on the box.
# >>> registry_parsers >>>
registry_harness_agents() {
	jq -r '
		to_entries
		| sort_by(.key)
		| .[]
		| select(.value.kind == "harness" and (.value.recipient_uuid | type) == "string")
		| [.key, .value.recipient_uuid]
		| select(all(test("[[:cntrl:]]") | not))
		| join("\u001f")
	' "$1"
}

# The first registered harness agent holding a per-recipient signing key on THIS box, as
# bc_slug / bc_uuid / bc_key. All three are left empty when no agent has a key of its
# own. That is one of two boxes, and bc_registered — `true` when the registry holds any
# harness agent at all, else `false` — tells them apart:
#
#   * a pre-cutover box (agents registered, none keyed), where the shared fallback is
#     necessarily still armed, because `load_recipient_keyring` refuses to boot a daemon
#     whose fallback is retired while any registered agent is unprovisioned;
#   * a box with no harness agent registered — every new router host until its first
#     agent lands — where that refusal has no one to name, so the daemon boots with the
#     fallback in either state (#338).
#
# `registry_harness_agents` selects exactly the entries the daemon indexes by recipient
# uuid, so "registered" here is the same set the daemon's refusal is computed over.
#
# The registry output is CAPTURED before it is iterated: `break`ing out of a loop reading
# straight from a live producer SIGPIPEs it, which under `pipefail` is the #172 class of
# bug this repo bans outright (tests/test_shell_pipeline_safety.py).
discover_recipient() {
	local agents slug uuid var value
	bc_slug=""
	bc_uuid=""
	bc_key=""
	bc_registered=false
	agents="$(registry_harness_agents "$1")"
	# Joined by the unit separator, never a tab, as wake-runner reads its entry (#541): a tab is
	# IFS whitespace, so `read` would merge two around an empty field. An entry holding a control
	# character is left out by the reader above, as no recipient this test could sign for.
	while IFS=$'\x1f' read -r slug uuid; do
		[[ -n "$slug" && -n "$uuid" ]] || continue
		bc_registered=true
		var="${BC_RECIPIENT_SECRET_PREFIX}$(slug_suffix "$slug")"
		value="$(env_value "$var")"
		if [[ -n "$value" ]]; then
			bc_slug="$slug"
			bc_uuid="$uuid"
			bc_key="$value"
			return 0
		fi
	done <<<"$agents"
	return 0
}
# <<< registry_parsers <<<

bc_fallback="$(bool_env "$BC_FALLBACK_VAR" true)" ||
	die "$BC_FALLBACK_VAR is set to a value the daemon would refuse to boot on: $(env_value "$BC_FALLBACK_VAR")"

# The shared value is required only while the fallback is armed: retired, it can verify
# nothing, so a box may carry it or not and the daemon serves the route either way (#337).
# Skipping on its absence alone would silently drop every basecradle case on exactly the
# hosts that never minted one — so it is "not wired" only when the daemon would demand it.
if [[ -z "$bc_secret" && "$bc_fallback" == "true" ]]; then
	log "basecradle route: $BC_SECRET_VAR not set in $ROUTER_ENV_FILE and the shared fallback is armed — not wired yet; skipping"
else
	bc_payload "$UNREGISTERED_RECIPIENT" "$BC_FALLBACK_DELIVERY" >"$workdir/bc-unregistered.json"
	# Route-enabled probe: an unsigned delivery answers 404 only when the daemon does not
	# serve the route at all. Everything else it can answer is a real assertion — an
	# unsigned delivery for an unknown recipient is rejected whatever state the fallback
	# is in (no key for it when retired, a digest mismatch when armed) — but it is a
	# config-INDEPENDENT one, which is exactly why it cannot double as case 4 post-cutover.
	probe="$(bc_post "$workdir/bc-unregistered.json" "0000000000000000000000000000000000000000000000000000000000000000" "$BC_FALLBACK_DELIVERY")"
	if [[ "$probe" == "404" ]]; then
		log "basecradle route: not enabled on the running daemon (404); skipping"
	else
		check "basecradle unsigned delivery rejected" 401 "$probe"
		command -v jq >/dev/null 2>&1 ||
			die "jq is required to read the agent registry (deploy/bin/wake-runner requires it too)"
		bc_agents="$(env_value "$BC_AGENTS_VAR")"
		[[ -n "$bc_agents" ]] || die "$BC_AGENTS_VAR not set in $ROUTER_ENV_FILE"
		[[ -r "$bc_agents" ]] || die "cannot read the agent registry at $bc_agents"
		discover_recipient "$bc_agents"

		if [[ -n "$bc_key" ]]; then
			bc_case_recipient="$bc_uuid"
			bc_case_secret="$bc_key"
			bc_case_key_path="recipient"
			log "basecradle recipient under test: ${bc_slug} (its own per-recipient key)"
		elif [[ "$bc_fallback" == "true" ]]; then
			# Pre-cutover: no agent holds a key of its own yet, so the route-wide secret
			# is the only key there is and the unregistered uuid is still safe to sign for.
			bc_case_recipient="$UNREGISTERED_RECIPIENT"
			bc_case_secret="$bc_secret"
			bc_case_key_path="fallback"
			log "basecradle recipient under test: none provisioned yet; using the shared fallback"
		elif [[ "$bc_registered" == "false" ]]; then
			# No harness agent is registered and the fallback is retired, so the keyring holds
			# no key at all and every delivery is rejected before its digest is read. There
			# is no key for cases 4 and 5 to separate the HMAC boundary under; case 6 below
			# still proves the retired fallback refuses the route-wide secret (#338).
			bc_case_recipient=""
			log "basecradle recipient under test: none — no harness agent is registered and the shared fallback is retired; skipping cases 4 and 5 (no key exists to verify under)"
		else
			die "a harness agent is registered but none holds a per-recipient signing key, and $BC_FALLBACK_VAR is off — the daemon could not have booted in this state"
		fi

		if [[ -n "$bc_case_recipient" ]]; then
			bc_payload "$bc_case_recipient" "$BC_DELIVERY" >"$workdir/bc.json"

			# Case 4 — a FORGED digest on the very body case 5 sends. 401 here and 200 there
			# differ in the digest alone, so this pair is the HMAC boundary and nothing else.
			check "basecradle forged digest rejected (key_path=${bc_case_key_path})" 401 \
				"$(bc_post "$workdir/bc.json" "0000000000000000000000000000000000000000000000000000000000000000" "$BC_DELIVERY")"

			# Case 5 — the same body, correctly signed. Verify admits it; the event is not in
			# the actionable set, so normalize records a deliberate ignore and NOTHING wakes.
			sig="$(bc_sign "$workdir/bc.json" "$bc_case_secret")" || die "could not sign case 5"
			check "basecradle valid sig, non-actionable event => no wake" 200 \
				"$(bc_post "$workdir/bc.json" "$sig" "$BC_DELIVERY")"

			# ...and it verified under the key we expected it to. This is the live proof that
			# the per-recipient keyring is in force on the box: the status code alone cannot
			# tell `key_path=recipient` from `key_path=fallback`.
			assert_journal_has "basecradle verified on key_path=${bc_case_key_path}" \
				"event=verify_key $(shown_source basecradle) .*key_path=${bc_case_key_path} .*delivery=${BC_DELIVERY}" \
				"$obs_since"

			# The route's INFO observability must reach journald too — this is the route the
			# #91 silent drop was found on, and the decision here is an *ignore*, which is
			# exactly the outcome that must never be indistinguishable from a silent drop.
			assert_journal_has "basecradle decision line emitted (#91)" \
				"event=delivery_decision $(shown_source basecradle) event_type=${BC_IGNORED_EVENT} decision=ignored .*delivery=${BC_DELIVERY}" \
				"$obs_since"
		fi

		# Case 6 — an unregistered recipient signed with the ROUTE-WIDE secret: the live
		# state of the shared fallback, which nothing else on the box states per delivery.
		if [[ "$bc_case_recipient" == "$UNREGISTERED_RECIPIENT" ]]; then
			log "basecradle shared fallback: already asserted by case 5 on this box; skipping"
		elif [[ -z "$bc_secret" ]]; then
			# Retired with no shared value on the box (#337): there is no route-wide secret
			# to refuse. The route probe above already sent this exact unregistered
			# recipient and asserted the 401, so a second send would prove nothing new.
			log "basecradle shared fallback: retired and $BC_SECRET_VAR is not set — nothing to refuse; the route probe already asserted an unknown recipient is rejected"
		else
			sig="$(bc_sign "$workdir/bc-unregistered.json" "$bc_secret")" || die "could not sign case 6"
			if [[ "$bc_fallback" == "true" ]]; then
				check "basecradle shared fallback armed, unknown recipient => no wake" 200 \
					"$(bc_post "$workdir/bc-unregistered.json" "$sig" "$BC_FALLBACK_DELIVERY")"
			else
				check "basecradle retired shared fallback refuses an unknown recipient" 401 \
					"$(bc_post "$workdir/bc-unregistered.json" "$sig" "$BC_FALLBACK_DELIVERY")"
			fi
		fi
	fi
fi

# --- probe route: the synthetic wake's injection point (#208) ---------------
#
# Two cases, and the first is the one that matters most:
#
#   7. the PUBLIC endpoint            -> 404  (Caddy masks it; the injection point is
#                                              on-box only, never internet-reachable)
#   8. LOOPBACK, bad signature        -> 401  (the daemon serves it locally and the
#                                              shared HMAC boundary rejects)
#
# Case 7 is a boundary assertion, not a liveness one: the probe route can fire a wake
# at ANY registered agent, so the one thing that must never be true is that it is
# reachable from the internet behind a single shared secret. It is asserted against the
# same public URL every other case uses, so a Caddyfile that lost the mask fails here.
#
# The mask is a rewrite to a path that names no route, so the daemon answers it exactly as
# it answers any unknown source (#428). This case deliberately asserts only the 404, never
# that the answer equals an unknown source's: the NOC runs this script against a freshly
# deployed tree BEFORE it applies that tree's Caddyfile, and the previous Caddyfile answered
# the path itself, so an equality check here would fail the deploy and roll it back, and the
# Caddyfile apply is held behind a deploy that did not land. tests/test_caddyfile.py pins
# the rewrite offline instead.
#
# Case 8 self-gates like basecradle's: skipped if the secret is unset, and skipped if
# the running daemon does not serve the route (a bad-sig probe returns 404, not 401).
# Both cases are safe against production — neither carries a valid signature, so
# nothing is ever normalized and no agent is ever woken.
PROBE_PUBLIC_URL="${SMOKE_BASE}/probe"
PROBE_LOCAL_URL="${PROBE_LOCAL_URL:-http://127.0.0.1:8000/webhooks/probe}"

probe_post() {
	local url=$1
	marked_curl -sS -o /dev/null -w '%{http_code}' --max-time 15 \
		-X POST "$url" \
		-H 'Content-Type: application/json' \
		-H 'X-BaseCradle-Probe-Event: probe.wake' \
		-H 'X-BaseCradle-Delivery: smoke-probe' \
		-H 'X-BaseCradle-Probe-Delivery: smoke-probe' \
		-H 'X-BaseCradle-Probe-Signature: sha256=0000000000000000000000000000000000000000000000000000000000000000' \
		--data-binary '{"harness_key":"__router-smoke-test-no-such-agent__","marker":"nope"}'
}

# Case 7 — ALWAYS asserted, secret or not: the public surface must deny this path
# whether or not the route is enabled on the daemon behind it.
check "probe injection point not reachable from the internet" 404 "$(probe_post "$PROBE_PUBLIC_URL")"

if [[ -z "$probe_secret" ]]; then
	log "probe route: secret not set in $ROUTER_ENV_FILE — not wired yet; skipping the loopback case"
else
	probe_local="$(probe_post "$PROBE_LOCAL_URL")"
	if [[ "$probe_local" == "404" ]]; then
		log "probe route: not enabled on the running daemon (404); skipping"
	else
		# Case 8 — the daemon serves it on loopback and rejects an unsigned delivery.
		check "probe bad signature rejected on loopback" 401 "$probe_local"
	fi
fi

# --- the wake's /proc: other accounts' argv stays hidden (#271) ---------------
#
# The box mounts /proc with `hidepid=invisible` so no account can read another's argv
# (basecradle-noc#694). That control did not reach a single agent session: the unit's
# sandbox gives it a private mount namespace with a fresh procfs instance, a procfs
# instance carries its own options, and every wake is a child of the unit. From inside
# a session the ruby agent read root's and vector's full argv (basecradle#545). The
# unit now mounts that instance with ProtectProc=invisible.
#
#   9. inside the unit's mount namespace, as its User=  -> PID 1 is invisible
#
# Asserted here, live, rather than trusted to the unit file, because systemd leaves
# ProtectProc= silently without effect on a kernel that lacks per-instance hidepid, and
# a unit file that is merged is not a unit file that is loaded. The check takes the
# unit's own User= and MainPID from systemd, so it follows the unit instead of a copy
# of it. PID 1 stands in for every other account: it always exists, it is always
# root's, and its argv is world-readable wherever hidepid is absent.
#
# The probe runs as the unprivileged principal inside the namespace and prints exactly
# one verdict:
#   hidden   — /proc/1 does not exist from there: hidepid=invisible holds
#   listed   — /proc/1 exists but its argv is unreadable: a weaker policy than declared
#   readable — PID 1's argv is readable: the leak itself
#   no-proc  — the principal cannot read its OWN /proc entry, so no answer above counts
# The self-read is what keeps `hidden` from being a vacuous pass: the same reader must
# first succeed on an entry hidepid never hides.
#
# The markers let tests/test_proc_isolation.py run these EXACT shipped bodies offline.
# >>> foreign_argv_probe >>>
FOREIGN_ARGV_PROBE='
if ! cat /proc/self/cmdline >/dev/null 2>&1; then echo no-proc
elif cat /proc/1/cmdline >/dev/null 2>&1; then echo readable
elif test -e /proc/1; then echo listed
else echo hidden
fi'
# <<< foreign_argv_probe <<<

# >>> proc_isolation >>>
# The super options of the procfs mounted at /proc, read from a mountinfo file, or
# `unknown`. Only the diagnosis on a failure: the verdict is the behaviour, never this.
proc_mount_options() {
	local mountinfo=$1 line opts=""
	local -a fields=()
	if [[ ! -r "$mountinfo" ]]; then
		printf 'unknown'
		return 0
	fi
	while IFS= read -r line; do
		# <id> <parent> <maj:min> <root> <mount point> <options> [<optional>…] - <fstype> <source> <super options>
		read -ra fields <<<"$line"
		[[ "${fields[4]:-}" == /proc && "$line" == *" - proc "* ]] || continue
		opts="${fields[${#fields[@]} - 1]}" # the last one listed is the one on top
	done <"$mountinfo"
	printf '%s' "${opts:-unknown}"
	return 0
}

assert_foreign_argv_hidden() {
	local name=$1 unit=$2 pid principal verdict err="$workdir/proc-isolation.err"
	pid="$(systemctl show --property=MainPID --value "$unit" 2>/dev/null || true)"
	principal="$(systemctl show --property=User --value "$unit" 2>/dev/null || true)"
	if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
		red "  FAIL  ${name}: ${unit} has no main process to look inside (MainPID=${pid:-unknown})"
		rc=1
		return 0
	fi
	if [[ -z "$principal" || "$principal" == root ]]; then
		red "  FAIL  ${name}: ${unit} runs as root, which hidepid never restricts"
		rc=1
		return 0
	fi
	# runuser is the same drop wake-runner takes into this namespace for every real wake.
	verdict="$(nsenter --target "$pid" --mount -- \
		runuser -u "$principal" -- /bin/sh -c "$FOREIGN_ARGV_PROBE" 2>"$err" || true)"
	case "$verdict" in
	hidden)
		green "  PASS  ${name}: PID 1 is invisible to ${principal} inside ${unit}'s namespace"
		;;
	readable | listed)
		if [[ "$verdict" == readable ]]; then
			red "  FAIL  ${name}: ${principal} can read PID 1's argv inside ${unit}'s namespace"
		else
			red "  FAIL  ${name}: ${principal} can see PID 1 inside ${unit}'s namespace (its argv is hidden)"
		fi
		red "        that namespace's /proc is mounted $(proc_mount_options "/proc/${pid}/mountinfo");"
		red "        the unit declares ProtectProc=invisible, which mounts it hidepid=invisible"
		rc=1
		;;
	*)
		red "  FAIL  ${name}: could not look inside ${unit}'s namespace as ${principal}: ${verdict:-no verdict}"
		if [[ -s "$err" ]]; then
			red "        $(<"$err")"
		fi
		rc=1
		;;
	esac
	return 0
}
# <<< proc_isolation <<<

# Case 9 — ALWAYS asserted: the leak it guards is open to every agent session on the
# box, whether or not any route is wired.
assert_foreign_argv_hidden "other accounts' argv hidden inside the wake's namespace (#271)" basecradle-router

# --- the edge's security headers (#437) ---------------------------------------
#
#  10. GET /up through the edge, over HTTP/1.1 and over HTTP/2  -> every header the installed
#      Caddyfile sets arrives exactly once, with the value it sets
#
# `tests/test_caddyfile.py` pins the header set in this tree's Caddyfiles, offline, and
# nothing else read a response header: the box's installed file could diverge from the
# repo's copy, or a Caddy release could stop applying `header` to a proxied answer, and
# every other case would stay green while the edge sent none of the set (#428, #432).
#
# The expected values are read from the INSTALLED Caddyfile, never from this tree's copy
# and never from a second copy here, for the reason case 7 gives: the NOC runs this script
# against a new tree BEFORE it applies that tree's Caddyfile, so a smoke assertion must hold
# under the old file and the new one alike (deploy/README.md), and only the file Caddy runs
# says what Caddy should send. What reading the installed file cannot catch is a file that
# simply stopped setting a header, which would be asserted against nothing, so a floor
# backs it: the six headers of #428 and #432, names only, never values.
#
# The floor obeys the same old-and-new rule, so it moves in one direction per commit:
#   - It may SHRINK in the commit that drops a header from the tree's Caddyfiles, which
#     `tests/test_edge_headers.py` forces, since it pins the floor inside every one of them.
#   - It may GROW only after every router box's INSTALLED Caddyfile already sets the new
#     name: a floor that grew in the same commit as the Caddyfile would fail every box
#     before that Caddyfile was applied, roll the deploy back, and hold the apply behind it.
#     A header added to the Caddyfile is asserted from the first apply regardless; only the
#     floor waits.
#
# The reader takes only the two forms this tree writes, each directly in the host's site
# block. One is `header <Name> "<value>"` with a value that is literal: no surrounding
# whitespace, which HTTP strips on the wire, and no `{`/`}`, which Caddy reads as a
# placeholder and substitutes before sending. The other is `header <Name> "{<var>}"`, where
# <var> is written by an earlier `map {path} {<var>} {` block whose entries are each
# `<exact path or default> "<literal value>"`; the value expected is the map's entry for the
# path this gate GETs, else its default, because that is what Caddy sends there (#440, the
# Content-Security-Policy that differs on /up). Any other `header` line (a matcher, a block,
# a +/- operation, an unquoted value, a trailing comment, one nested in a sub-block, which
# applies only to what that block matches) and any other `map` in the site (another input,
# a regular-expression key, a second writer of a variable) is refused by line number, never
# guessed at, so a Caddyfile that outgrows the reader turns this gate red instead of quietly
# asserting less.
#
# Asserted unconditionally, like cases 7 and 9: the edge fronts every route, wired or not.
# Read-only: one GET of the liveness path per protocol.
#
# The markers let tests/test_edge_headers.py run these EXACT shipped bodies offline.
# >>> edge_headers >>>
EDGE_FLOOR_HEADERS=(
	Strict-Transport-Security
	X-Content-Type-Options
	X-Frame-Options
	Referrer-Policy
	Permissions-Policy
	Content-Security-Policy
)

# ASCII lower case, for comparing header names: HTTP/2 sends every name lower-cased. `tr`,
# because bash 3.2 (macOS) has no `${x,,}`; a here-string, so there is no pipeline. Each
# name is lowered once, where it is read, never inside a comparison loop.
lower() {
	LC_ALL=C tr '[:upper:]' '[:lower:]' <<<"$1"
}

# caddy_site_headers <caddyfile> <site> <path>: the `header` directives the site block for
# <site> sets on an answer to <path>, into the parallel arrays SITE_HEADER_NAMES (as
# written), SITE_HEADER_KEYS (lower case) and SITE_HEADER_VALUES. On a refusal it returns
# non-zero with the reason in SITE_HEADER_ERROR. Blocks are read the way `caddy fmt` lays
# them out: a line ending `{` opens one and a line that is only `}` closes it, either may
# carry a trailing comment.
caddy_site_headers() {
	local file=$1 site=$2 path=$3 line shape name key value var n=0 depth=0 i
	local in_site=false found=false in_map=false map_var="" map_hit="" map_default="" map_keys=""
	local header_re='^header[[:space:]]+([A-Za-z0-9-]+)[[:space:]]+"([^"\\{}]*)"$'
	local header_var_re='^header[[:space:]]+([A-Za-z0-9-]+)[[:space:]]+"[{]([a-z_]+)[}]"$'
	local map_re='^map[[:space:]]+[{]path[}][[:space:]]+[{]([a-z_]+)[}][[:space:]]+[{]$'
	local entry_re='^(default|/[^[:space:]"\\{}]*)[[:space:]]+"([^"\\{}]*)"$'
	# What each map read so far resolves to for <path>, in parallel (bash 3.2 has no
	# associative arrays).
	local -a map_vars=() map_values=()
	SITE_HEADER_NAMES=()
	SITE_HEADER_KEYS=()
	SITE_HEADER_VALUES=()
	SITE_HEADER_ERROR=""
	if [[ ! -f "$file" || ! -r "$file" ]]; then
		SITE_HEADER_ERROR="cannot read the installed Caddyfile ${file}"
		return 1
	fi
	while IFS= read -r line || [[ -n "$line" ]]; do
		n=$((n + 1))
		line="${line#"${line%%[![:space:]]*}"}"
		line="${line%"${line##*[![:space:]]}"}"
		if [[ -z "$line" || "$line" == \#* ]]; then
			continue
		fi
		# Inside a map: an entry, or the brace that closes it. Caddy compares an entry's key
		# to the whole path, so the entry for <path> wins and the default answers otherwise.
		if $in_map; then
			shape="${line%%[[:space:]]#*}"
			if [[ "$shape" == "}" ]]; then
				in_map=false
				depth=$((depth - 1))
				value="${map_hit:-$map_default}"
				if [[ -z "$value" ]]; then
					SITE_HEADER_ERROR="${file}:${n}: the map writing {${map_var}} sets nothing for ${path} and has no default"
					return 1
				fi
				map_vars+=("$map_var")
				map_values+=("$value")
				continue
			fi
			key=""
			value=""
			if [[ "$line" =~ $entry_re ]]; then
				key="${BASH_REMATCH[1]}"
				value="${BASH_REMATCH[2]}"
			fi
			if [[ -z "$value" || "$value" != "${value#[[:space:]]}" ||
				"$value" != "${value%[[:space:]]}" || "$map_keys" == *" ${key} "* ]]; then
				SITE_HEADER_ERROR="${file}:${n}: a map entry this gate cannot read: ${line}"
				return 1
			fi
			map_keys+=" ${key} "
			if [[ "$key" == "$path" ]]; then
				map_hit=$value
			elif [[ "$key" == default ]]; then
				map_default=$value
			fi
			continue
		fi
		if $in_site && [[ "$line" =~ ^map([[:space:]]|$) ]]; then
			var=""
			if ((depth == 1)) && [[ "$line" =~ $map_re ]]; then
				var="${BASH_REMATCH[1]}"
			fi
			for ((i = 0; i < ${#map_vars[@]}; i++)); do
				if [[ "${map_vars[i]}" == "$var" ]]; then
					var=""
				fi
			done
			if [[ -z "$var" ]]; then
				SITE_HEADER_ERROR="${file}:${n}: a map this gate cannot read: ${line}"
				return 1
			fi
			in_map=true
			map_var=$var
			map_hit=""
			map_default=""
			map_keys=""
			depth=$((depth + 1))
			continue
		fi
		if $in_site && [[ "$line" =~ ^header([[:space:]]|$) ]]; then
			name=""
			value=""
			if ((depth == 1)) && [[ "$line" =~ $header_re ]]; then
				name="${BASH_REMATCH[1]}"
				value="${BASH_REMATCH[2]}"
			elif ((depth == 1)) && [[ "$line" =~ $header_var_re ]]; then
				name="${BASH_REMATCH[1]}"
				var="${BASH_REMATCH[2]}"
				for ((i = 0; i < ${#map_vars[@]}; i++)); do
					if [[ "${map_vars[i]}" == "$var" ]]; then
						value="${map_values[i]}"
					fi
				done
			fi
			if [[ -z "$value" || "$value" != "${value#[[:space:]]}" ||
				"$value" != "${value%[[:space:]]}" ]]; then
				SITE_HEADER_ERROR="${file}:${n}: a header directive this gate cannot read: ${line}"
				return 1
			fi
			key="$(lower "$name")"
			for ((i = 0; i < ${#SITE_HEADER_KEYS[@]}; i++)); do
				if [[ "${SITE_HEADER_KEYS[i]}" == "$key" ]]; then
					SITE_HEADER_ERROR="${file}:${n}: sets ${name} a second time"
					return 1
				fi
			done
			SITE_HEADER_NAMES+=("$name")
			SITE_HEADER_KEYS+=("$key")
			SITE_HEADER_VALUES+=("$value")
			continue
		fi
		# Only the block structure is read from any other line, so a trailing comment on it
		# is dropped first.
		shape="${line%%[[:space:]]#*}"
		if [[ "$shape" == "}" ]]; then
			depth=$((depth - 1))
			if ((depth == 0)); then
				in_site=false
			fi
			continue
		fi
		if ((depth == 0)) && [[ "$shape" == "$site {" ]]; then
			in_site=true
			found=true
		fi
		if [[ "$shape" == *"{" ]]; then
			depth=$((depth + 1))
		fi
	done <"$file"
	if ! $found; then
		SITE_HEADER_ERROR="${file} has no site block \`${site} {\`"
		return 1
	fi
	return 0
}

# edge_response <dump>: a `curl -D` header dump, into RESP_PROTO (the status line's
# protocol, so the HTTP/2 case proves it was HTTP/2 and not a quiet fall-back to 1.1) and
# the parallel arrays RESP_KEYS (lower case) / RESP_VALUES (trimmed, as HTTP trims them).
edge_response() {
	local dump=$1 line value first=true
	RESP_PROTO=""
	RESP_KEYS=()
	RESP_VALUES=()
	while IFS= read -r line || [[ -n "$line" ]]; do
		line="${line%$'\r'}"
		if $first; then
			RESP_PROTO="${line%% *}"
			first=false
			continue
		fi
		if [[ -z "$line" ]]; then
			break
		fi
		if [[ "$line" != *:* ]]; then
			continue
		fi
		value="${line#*:}"
		value="${value#"${value%%[![:space:]]*}"}"
		value="${value%"${value##*[![:space:]]}"}"
		RESP_KEYS+=("$(lower "${line%%:*}")")
		RESP_VALUES+=("$value")
	done <"$dump"
	return 0
}

# Every floor header must be one the installed site sets.
assert_edge_floor() {
	local floor key i set
	for floor in "${EDGE_FLOOR_HEADERS[@]}"; do
		key="$(lower "$floor")"
		set=false
		for ((i = 0; i < ${#SITE_HEADER_KEYS[@]}; i++)); do
			if [[ "${SITE_HEADER_KEYS[i]}" == "$key" ]]; then
				set=true
			fi
		done
		if $set; then
			green "  PASS  edge header ${floor} is set by the installed Caddyfile"
		else
			red "  FAIL  edge header ${floor} is not set by the installed Caddyfile"
			rc=1
		fi
	done
	return 0
}

# assert_edge_headers <url> <curl protocol flag> <protocol>: GET <url> and assert every
# header the installed site sets arrived exactly once with its value, one line each.
assert_edge_headers() {
	local url=$1 flag=$2 proto=$3 dump="$workdir/edge-headers.dump" err="$workdir/edge-headers.err"
	local i j want got count
	# Emptied first, so a curl that wrote nothing can never be read as an earlier answer.
	: >"$dump"
	if ! curl --resolve "$EDGE_PIN" -sS -D "$dump" -o /dev/null --max-time 15 "$flag" "$url" 2>"$err"; then
		red "  FAIL  edge headers over ${proto}: GET ${url} failed: $(<"$err")"
		rc=1
		return 0
	fi
	if [[ ! -s "$dump" ]]; then
		red "  FAIL  edge headers over ${proto}: GET ${url} returned no headers to read"
		rc=1
		return 0
	fi
	edge_response "$dump"
	if [[ "$RESP_PROTO" != "$proto" ]]; then
		red "  FAIL  edge headers over ${proto}: answered over ${RESP_PROTO:-nothing} (EXPECTED ${proto})"
		rc=1
		return 0
	fi
	for ((i = 0; i < ${#SITE_HEADER_KEYS[@]}; i++)); do
		want="${SITE_HEADER_VALUES[i]}"
		count=0
		got=""
		for ((j = 0; j < ${#RESP_KEYS[@]}; j++)); do
			if [[ "${RESP_KEYS[j]}" == "${SITE_HEADER_KEYS[i]}" ]]; then
				count=$((count + 1))
				got="${RESP_VALUES[j]}"
			fi
		done
		if ((count == 0)); then
			red "  FAIL  edge header ${SITE_HEADER_NAMES[i]} over ${proto}: absent (EXPECTED ${want})"
			rc=1
		elif ((count > 1)); then
			red "  FAIL  edge header ${SITE_HEADER_NAMES[i]} over ${proto}: sent ${count} times (EXPECTED once: ${want})"
			rc=1
		elif [[ "$got" != "$want" ]]; then
			red "  FAIL  edge header ${SITE_HEADER_NAMES[i]} over ${proto}: ${got} (EXPECTED ${want})"
			rc=1
		else
			green "  PASS  edge header ${SITE_HEADER_NAMES[i]} over ${proto}: ${got}"
		fi
	done
	return 0
}
# <<< edge_headers <<<

EDGE_PATH=/up
EDGE_URL="https://${SMOKE_HOST}${EDGE_PATH}"
if caddy_site_headers "$CADDYFILE" "$SMOKE_HOST" "$EDGE_PATH"; then
	assert_edge_floor
	assert_edge_headers "$EDGE_URL" --http1.1 HTTP/1.1
	assert_edge_headers "$EDGE_URL" --http2 HTTP/2
else
	red "  FAIL  edge security headers: ${SITE_HEADER_ERROR}"
	rc=1
fi

echo
if [[ $rc -eq 0 && "$github_enabled" == "true" ]]; then
	green "LIVE SMOKE TEST PASSED — the running daemon enforces the #52 trust gate."
elif [[ $rc -eq 0 ]]; then
	green "LIVE SMOKE TEST PASSED — github is not enabled on this daemon, so the #52 trust gate was not under test."
else
	red "LIVE SMOKE TEST FAILED — the running daemon does NOT behave as expected. Do NOT consider this deploy done."
fi
exit $rc
