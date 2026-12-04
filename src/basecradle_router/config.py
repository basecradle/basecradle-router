"""Router configuration, loaded from the environment.

No secrets live in the repo. The non-secret agent registry (which repo maps to
which OS user, clone, and bot identity) is a JSON file whose path is given by an
env var; the webhook secrets are read straight from the environment.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit

from basecradle_router.breaker import BreakerConfig
from basecradle_router.control import DEFAULT_CONTROL_SOCKET
from basecradle_router.evidence import DEFAULT_EVIDENCE_FILE
from basecradle_router.models import Agent, Recipient, WakeKind, _require_repo
from basecradle_router.retry import DEFAULT_RETRY_FILE
from basecradle_router.secret import Secret
from basecradle_router.wakelock import DEFAULT_LOCK_DIR

_EMPTY: Mapping[str, Agent] = MappingProxyType({})

ENV_PREFIX = "BASECRADLE_ROUTER_"
_AGENTS_VAR = f"{ENV_PREFIX}AGENTS"
_ENABLED_ROUTES_VAR = f"{ENV_PREFIX}ENABLED_ROUTES"
_DEFAULT_ENABLED_ROUTES = ("github",)
_GITHUB_TRUSTED_ACTORS_VAR = f"{ENV_PREFIX}GITHUB_TRUSTED_ACTORS"
#: A captain's GitHub App bot login, refused on the trust allow-list at boot (#369). An
#: agent's slug is its repo's name plus ``-ai``, and every fleet repo is ``basecradle-<name>``,
#: so a captain's bot is ``basecradle-<name>-ai[bot]``; the capital's repo is the bare
#: ``basecradle``, so its bot (``basecradle-ai[bot]``) never has this shape.
_CAPTAIN_BOT_LOGIN = re.compile(r"basecradle-.+-ai\[bot\]", re.IGNORECASE)

_BREAKER_PREFIX = f"{ENV_PREFIX}WAKE_BREAKER_"
_BREAKER_MAX_VAR = f"{_BREAKER_PREFIX}MAX"
_BREAKER_WINDOW_VAR = f"{_BREAKER_PREFIX}WINDOW"
_BREAKER_COOLDOWN_VAR = f"{_BREAKER_PREFIX}COOLDOWN"
_BREAKER_STREAM_MAX_VAR = f"{_BREAKER_PREFIX}STREAM_MAX"

_DEDUP_TTL_VAR = f"{ENV_PREFIX}DEDUP_TTL"

_WAKE_LOCK_DIR_VAR = f"{ENV_PREFIX}WAKE_LOCK_DIR"
_EVIDENCE_FILE_VAR = f"{ENV_PREFIX}EVIDENCE_FILE"
_RETRY_FILE_VAR = f"{ENV_PREFIX}RETRY_FILE"
_CONTROL_SOCKET_VAR = f"{ENV_PREFIX}CONTROL_SOCKET"
_ADMIN_CMD_VAR = f"{ENV_PREFIX}ADMIN_CMD"
_SELF_URL_VAR = f"{ENV_PREFIX}SELF_URL"

#: Where the synthetic-probe injector POSTs its signed test delivery: **the daemon's
#: own loopback listener**, the same socket the systemd unit binds
#: (``uvicorn --host 127.0.0.1 --port 8000``). Loopback and not the public hostname on
#: purpose — the probe must exercise the daemon, not Caddy's TLS front end, and the
#: injection point is deliberately not reachable from the internet (every host's Caddyfile
#: rewrites ``/webhooks/probe`` to a path that names no route, so the daemon answers it as
#: an unknown source, #428).
DEFAULT_SELF_URL = "http://127.0.0.1:8000"

#: Where the deploy installs the wrapper that runs a probe with the daemon's own
#: runtime credentials — the path an emitted claim's ``prove.cmd`` names. Lives here
#: rather than in :mod:`basecradle_router.claims` so every environment-derived
#: setting has exactly one home.
DEFAULT_ADMIN_CMD = "/opt/basecradle-router/app/deploy/bin/router-admin"

_WAKE_LANES_VAR = f"{ENV_PREFIX}WAKE_LANES"
#: Concurrent-wake ceiling across *all* agents (the wake scheduler's pool size,
#: basecradle-router#182). Deliberately a fixed default, not derived from
#: ``os.cpu_count()`` — the incident's starvation came exactly from capacity being an
#: implicit artifact of the box's vCPU count. A busy agent holds exactly one lane, so
#: this binds only when this many *distinct* agents wake at once; 8 is generous
#: headroom over the current fleet, and the NOC tunes it to the box's memory.
DEFAULT_WAKE_LANES = 8


class ConfigError(Exception):
    """Configuration is missing or malformed. The message names the fix."""


@dataclass(frozen=True, slots=True)
class Config:
    """Everything the daemon needs that isn't code.

    ``agents`` maps an agent's stable ``key`` (a ``owner/name`` repo for a github
    builder, a bare slug for a harness agent) to the agent to wake;
    ``recipient_index`` maps a harness agent's BaseCradle user uuid to the same
    agent, so a basecradle event resolves by ``recipient_uuid`` while github
    resolves by repo; ``harness_index`` maps every agent's ``harness_key`` (its OS
    user — the universal identity) to it, which is how a source that addresses an
    agent *as an agent* rather than through one platform's naming resolves;
    ``webhook_secrets`` maps a route name to its route-wide signing secret, held as a
    :class:`~basecradle_router.secret.Secret` so no representation of the config can
    print it (#317) — one entry per enabled route whose variable is set, which every
    route that needs one is required to have at boot (see
    :func:`~basecradle_router.app.build_registry`); ``enabled_routes``
    is the set of routes the daemon will accept events for.
    """

    agents: Mapping[str, Agent]
    enabled_routes: frozenset[str]
    webhook_secrets: Mapping[str, Secret]
    recipient_index: Mapping[str, Agent] = field(default_factory=lambda: _EMPTY)
    harness_index: Mapping[str, Agent] = field(default_factory=lambda: _EMPTY)

    def agent_for(self, key: str) -> Agent:
        try:
            return self.agents[key]
        except KeyError:
            raise ConfigError(
                f"no agent registered for {key!r}; add it to the registry at {_AGENTS_VAR}"
            ) from None

    def agent_for_recipient(self, recipient: Recipient) -> Agent:
        """Resolve a normalized event's :class:`Recipient` to its agent.

        Dispatches on the recipient's source-set tag without naming any source:
        ``"repo"`` is a direct key lookup (a github builder's key *is* its repo);
        ``"recipient_uuid"`` consults the harness-agent index; ``"harness_key"``
        consults the by-OS-user index. An unknown tag or an unregistered value is a
        loud :class:`ConfigError` (a registry gap), never a silent miss.
        """
        if recipient.by == "repo":
            return self.agent_for(recipient.value)
        if recipient.by == "recipient_uuid":
            try:
                return self.recipient_index[recipient.value]
            except KeyError:
                raise ConfigError(
                    f"no agent registered for recipient_uuid {recipient.value!r}; "
                    f"add it to the registry at {_AGENTS_VAR}"
                ) from None
        if recipient.by == "harness_key":
            try:
                return self.harness_index[recipient.value]
            except KeyError:
                raise ConfigError(
                    f"no agent registered for harness_key {recipient.value!r}; "
                    f"add it to the registry at {_AGENTS_VAR}"
                ) from None
        raise ConfigError(f"unknown recipient kind {recipient.by!r}")

    def resolvable_by(self, agent: Agent) -> frozenset[str]:
        """The :class:`Recipient` tags under which ``agent`` can actually be resolved.

        The inverse of :meth:`agent_for_recipient`, and derived from the very same
        two indexes rather than from the agent's kind — so it cannot drift out of
        step with what resolution really does, and it names no event source. The
        wake-edge claims emitter pairs this with each enabled route's
        :attr:`~basecradle_router.routes.base.Route.recipient_kind` to answer *"is a
        webhook edge armed for this agent?"* — the question a parked builder with no
        re-wake path (basecradle/basecradle#460, instance 4) answers ``no`` to while
        looking perfectly healthy.

        A ``"repo"`` entry requires the key to be repo-shaped as well as present:
        every agent is in ``agents``, but a harness agent is keyed by a bare slug
        that no ``Recipient(by="repo", …)`` can ever carry.

        ``"harness_key"`` is the tag every registered agent carries, builder and
        harness agent alike — it is the OS user, the universal identity. It is still
        checked against the index rather than assumed, for the same reason as the
        other two: the answer must be *what resolution would actually do*, so that
        two registry entries collapsing onto one harness instance report the tag for
        the entry that owns it and not for its shadow.
        """
        kinds = set()
        if self.agents.get(agent.key) is agent and _is_repo_key(agent.key):
            kinds.add("repo")
        uuid = agent.recipient_uuid
        if uuid and self.recipient_index.get(uuid) is agent:
            kinds.add("recipient_uuid")
        if self.harness_index.get(agent.harness_key) is agent:
            kinds.add("harness_key")
        return frozenset(kinds)

    def webhook_secret(self, route: str) -> Secret:
        try:
            return self.webhook_secrets[route]
        except KeyError:
            raise ConfigError(
                f"no webhook secret for route {route!r}; set {route_secret_var(route)}"
            ) from None


def _is_repo_key(key: str) -> bool:
    try:
        _require_repo(key, "agent key")
    except ValueError:
        return False
    return True


def route_secret_var(route: str) -> str:
    """The env var name holding ``route``'s route-wide signing secret.

    Public because it is a *contract*, not an implementation detail: the basecradle
    route derives its per-recipient variants by suffixing this exact name with the
    recipient agent's slug (see
    :data:`~basecradle_router.routes.basecradle.RECIPIENT_SECRET_PREFIX`), so a rename
    here moves both halves of the surface in one commit instead of silently orphaning
    the per-recipient keys.
    """
    return f"{ENV_PREFIX}{route.upper()}_WEBHOOK_SECRET"


def _split_csv(raw: str) -> frozenset[str]:
    """Parse a comma-separated env value into stripped, non-empty items."""
    return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _load_agents(path: str) -> tuple[dict[str, Agent], dict[str, Agent], dict[str, Agent]]:
    """Parse the registry into ``(by-key, by-recipient_uuid, by-harness_key)``.

    An entry's ``kind`` selects how it is read: absent or ``"github"`` is a
    builder (keyed by its ``owner/name`` repo, woken via ``claude``); ``"harness"``
    is a non-builder harness agent (keyed by its bare slug, woken via its ``wake_bin``,
    resolved for basecradle events by its ``recipient_uuid``). Existing github
    entries — which carry no ``kind`` — therefore load unchanged.

    The by-``harness_key`` index is built for **every** entry whatever its kind,
    because the OS user is the one identity every agent has. Two entries sharing an
    OS user are *one harness instance* by definition (constitution → unified
    identity, and the reason the lock is keyed on it), so the first in registry
    order wins rather than raising: unlike a duplicated ``recipient_uuid`` — which
    would misroute one agent's events to another — a shared ``harness_key``
    resolves to the same instance either way, which is the correct answer.
    """
    try:
        raw = json.loads(_read(path))
    except FileNotFoundError:
        raise ConfigError(f"agent registry file not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"agent registry at {path} is not valid JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"agent registry at {path} must be a JSON object of key -> fields")

    agents: dict[str, Agent] = {}
    by_recipient: dict[str, Agent] = {}
    by_harness: dict[str, Agent] = {}
    for key, fields in raw.items():
        if not isinstance(fields, dict):
            raise ConfigError(f"agent entry for {key!r} must be a JSON object")
        kind = fields.get("kind", "github")
        if kind == "github":
            agent = _build_github_agent(key, fields)
        elif kind == "harness":
            agent = _build_harness_agent(key, fields)
            # The recipient_uuid index must be a bijection: two entries claiming the
            # same uuid would silently misroute one agent's events to the other.
            # Fail loudly, matching the rest of load_config's posture (no silent miss).
            if agent.recipient_uuid in by_recipient:
                raise ConfigError(
                    f"agent entry for {key!r} reuses recipient_uuid "
                    f"{agent.recipient_uuid!r}, already claimed by "
                    f"{by_recipient[agent.recipient_uuid].key!r}"
                )
            by_recipient[agent.recipient_uuid] = agent
        else:
            raise ConfigError(
                f"agent entry for {key!r} has unknown kind {kind!r} "
                "(expected 'github' or 'harness')"
            )
        agents[key] = agent
        by_harness.setdefault(agent.harness_key, agent)
    return agents, by_recipient, by_harness


def _build_github_agent(key: str, fields: dict) -> Agent:
    # A github builder is keyed by the repo it captains; preserve the owner/name
    # shape check the legacy registry relied on (the same rule models.py enforces
    # on a repo, so the two key-spaces stay disjoint — see _build_harness_agent).
    try:
        _require_repo(key, "github agent key")
    except ValueError as exc:
        raise ConfigError(f"agent entry for {key!r} is invalid: {exc}") from None
    try:
        return Agent(
            key=key,
            os_user=fields["os_user"],
            clone_path=fields["clone_path"],
            wake_kind=WakeKind.CLAUDE,
            bot_slug=fields["bot_slug"],
        )
    except KeyError as exc:
        raise ConfigError(f"agent entry for {key!r} is missing {exc.args[0]!r}") from None
    except ValueError as exc:
        raise ConfigError(f"agent entry for {key!r} is invalid: {exc}") from None


def _build_harness_agent(key: str, fields: dict) -> Agent:
    # A harness agent is keyed by a bare slug, never an ``owner/name`` repo —
    # which keeps it out of the github key-space, so a ``Recipient(by="repo")``
    # lookup can never resolve to a harness agent and feed it a builder's trigger.
    if "/" in key:
        raise ConfigError(
            f"agent entry for {key!r} is invalid: a harness agent key must be a "
            "bare slug (no '/'), not an 'owner/name' repo"
        )
    try:
        return Agent(
            key=key,
            os_user=fields["os_user"],
            clone_path=fields["clone_path"],
            wake_kind=WakeKind.HARNESS,
            recipient_uuid=fields["recipient_uuid"],
            wake_bin=fields["wake_bin"],
        )
    except KeyError as exc:
        raise ConfigError(f"agent entry for {key!r} is missing {exc.args[0]!r}") from None
    except ValueError as exc:
        raise ConfigError(f"agent entry for {key!r} is invalid: {exc}") from None


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build a :class:`Config` from ``env`` (defaults to ``os.environ``).

    Raises :class:`ConfigError`, naming the missing/invalid variable, if any
    required configuration is absent — required here means the agent registry and a
    non-empty route list.

    Each enabled route's signing secret is *loaded* here but *demanded* by
    :func:`~basecradle_router.app.build_registry`, once the routes exist to say whether
    they need one: whether a route ever reads its route-wide secret depends on that
    route's own config (the basecradle route stops reading it when its shared fallback
    is retired, #337), which this loader cannot see without learning a source's
    vocabulary. A blank value is treated as unset, so it is demanded exactly as an
    absent one is and never becomes an empty HMAC key.
    """

    env = os.environ if env is None else env

    agents_path = env.get(_AGENTS_VAR)
    if not agents_path:
        raise ConfigError(f"{_AGENTS_VAR} is required (path to the agent registry JSON)")
    agents, by_recipient, by_harness = _load_agents(agents_path)

    raw_routes = env.get(_ENABLED_ROUTES_VAR)
    if raw_routes is None:
        enabled = frozenset(_DEFAULT_ENABLED_ROUTES)
    else:
        enabled = _split_csv(raw_routes)
        if not enabled:
            raise ConfigError(f"{_ENABLED_ROUTES_VAR} is set but lists no routes")

    secrets: dict[str, Secret] = {}
    for route in enabled:
        secret = env.get(route_secret_var(route))
        if secret:
            secrets[route] = Secret(secret)

    return Config(
        agents=MappingProxyType(agents),
        enabled_routes=enabled,
        webhook_secrets=MappingProxyType(secrets),
        recipient_index=MappingProxyType(by_recipient),
        harness_index=MappingProxyType(by_harness),
    )


def _int_env(env: Mapping[str, str], var: str, default: int) -> int:
    raw = env.get(var)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        raise ConfigError(f"{var} must be an integer, got {raw!r}") from None


def _float_env(env: Mapping[str, str], var: str, default: float) -> float:
    raw = env.get(var)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        raise ConfigError(f"{var} must be a number, got {raw!r}") from None


def load_breaker_config(env: Mapping[str, str] | None = None) -> BreakerConfig:
    """Build the wake-rate breaker's :class:`BreakerConfig` from ``env``.

    All four knobs are optional with generous safe defaults (so a deployment that
    sets none still gets the runaway backstop): ``BASECRADLE_ROUTER_WAKE_BREAKER_MAX``
    (per-agent wakes per window, default 20), ``_WINDOW`` (rolling window seconds,
    default 60), ``_COOLDOWN`` (halt seconds after a trip, default 60), and
    ``_STREAM_MAX`` (per-(agent, stream) wakes per window, default 15; ``0`` disables
    the per-stream scope). An unparseable or out-of-range value is a loud
    :class:`ConfigError` naming the variable, never a silent fallback to the default.
    """
    env = os.environ if env is None else env
    try:
        return BreakerConfig(
            max_wakes=_int_env(env, _BREAKER_MAX_VAR, 20),
            window=_float_env(env, _BREAKER_WINDOW_VAR, 60.0),
            cooldown=_float_env(env, _BREAKER_COOLDOWN_VAR, 60.0),
            stream_max_wakes=_int_env(env, _BREAKER_STREAM_MAX_VAR, 15),
        )
    except ValueError as exc:
        raise ConfigError(f"invalid wake breaker configuration: {exc}") from exc


def load_dedup_ttl(env: Mapping[str, str] | None = None) -> float:
    """The delivery-dedup TTL in seconds, from ``BASECRADLE_ROUTER_DEDUP_TTL``.

    Optional with a generous default (600 s): the "recently-woke delivery" cache
    that collapses a duplicate webhook delivery into a single wake
    (basecradle-router#133). ``0`` disables dedup; a negative value is a loud
    :class:`ConfigError` naming the variable, never a silent fallback. See
    :mod:`basecradle_router.dedup`.
    """
    env = os.environ if env is None else env
    ttl = _float_env(env, _DEDUP_TTL_VAR, 600.0)
    if ttl < 0:
        raise ConfigError(f"{_DEDUP_TTL_VAR} must be >= 0 (0 disables dedup), got {ttl!r}")
    return ttl


def load_wake_lanes(env: Mapping[str, str] | None = None) -> int:
    """The wake scheduler's concurrent-wake ceiling, from ``BASECRADLE_ROUTER_WAKE_LANES``.

    Optional with a fixed, box-independent default (:data:`DEFAULT_WAKE_LANES`): the
    number of wakes that may run at once across all agents (basecradle-router#182). It
    is a *total* ceiling, not a per-agent limit — the scheduler already runs at most one
    wake per agent — so it only binds when that many distinct agents wake concurrently.
    Must be ``>= 1``; a non-integer or out-of-range value is a loud :class:`ConfigError`
    naming the variable, never a silent fallback to the default.
    """
    env = os.environ if env is None else env
    lanes = _int_env(env, _WAKE_LANES_VAR, DEFAULT_WAKE_LANES)
    if lanes < 1:
        raise ConfigError(f"{_WAKE_LANES_VAR} must be >= 1, got {lanes}")
    return lanes


def load_wake_lock_dir(env: Mapping[str, str] | None = None) -> str:
    """The NOC wake-lock directory, from ``BASECRADLE_ROUTER_WAKE_LOCK_DIR``.

    Optional, defaulting to the capital-pinned
    :data:`~basecradle_router.wakelock.DEFAULT_LOCK_DIR`. It is configurable for two
    reasons: the freeze-readability self-test must be demonstrable against a
    throwaway directory rather than the live locks, and — the load-bearing one — a
    router reading a *different* directory than the NOC writes to is the exact
    "the control existed but was never read" failure (basecradle/basecradle#460,
    instance 2). A silent hard-coded constant cannot be compared against the NOC's;
    a named, banner-logged, self-test-reported setting can.
    """
    env = os.environ if env is None else env
    raw = (env.get(_WAKE_LOCK_DIR_VAR) or "").strip()
    return raw or DEFAULT_LOCK_DIR


def load_admin_cmd(env: Mapping[str, str] | None = None) -> str:
    """The admin CLI wrapper's on-box path, from ``BASECRADLE_ROUTER_ADMIN_CMD``.

    Optional, defaulting to :data:`DEFAULT_ADMIN_CMD`. It is what an emitted claim's
    ``prove.cmd`` names, so the NOC schedules one stable path and never reconstructs
    the privilege drop, the env file, or the venv itself; the override exists for a
    box whose tree is not at the standard location.
    """
    env = os.environ if env is None else env
    raw = (env.get(_ADMIN_CMD_VAR) or "").strip()
    return raw or DEFAULT_ADMIN_CMD


def load_self_url(env: Mapping[str, str] | None = None) -> str:
    """The daemon's own base URL, from ``BASECRADLE_ROUTER_SELF_URL``.

    Optional, defaulting to :data:`DEFAULT_SELF_URL`. Read only by the
    synthetic-probe injector (:mod:`basecradle_router.probe`), which POSTs a signed
    test delivery back at the running daemon so the probe traverses the *real*
    accept path — the HTTP front end, the registry lookup, the HMAC verify, the
    normalize — rather than a library call that would prove none of it. The override
    exists for a box whose daemon binds a different port; it must stay a loopback
    address, because a probe routed through the public front end would prove Caddy's
    liveness and quietly stop proving the daemon's, and would send the probe's signed
    delivery off loopback, where any front end it crosses can log it.

    **The rule is enforced, not only documented** (basecradle-router#529): a value whose
    host is not a loopback IP literal raises :class:`ConfigError` naming the variable,
    so the probe refuses to start rather than send anything. A literal and not a name,
    ``localhost`` included: a name is whatever the resolver answers, and the rule is
    about where the request goes.
    """
    env = os.environ if env is None else env
    raw = (env.get(_SELF_URL_VAR) or "").strip()
    url = (raw or DEFAULT_SELF_URL).rstrip("/")
    if not _is_loopback_url(url):
        raise ConfigError(
            f"{_SELF_URL_VAR}={raw!r} is not an http(s) URL on a loopback address; it must "
            f"name the daemon's own loopback listener by IP (e.g. {DEFAULT_SELF_URL})"
        )
    return url


def _is_loopback_url(url: str) -> bool:
    """Whether ``url`` is exactly ``http(s)://<loopback IP literal>[:port]`` and nothing more.

    Nothing more because the injector appends the route's path to the base, so a path,
    query or fragment of its own sends the probe somewhere other than the route, and
    userinfo is a credential nothing here uses. An IPv4-mapped IPv6 address is judged by
    the IPv4 address it carries: whether ``is_loopback`` sees through the mapping changed
    in Python 3.13, and the verdict must not depend on the interpreter.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def load_evidence_path(env: Mapping[str, str] | None = None) -> str | None:
    """The evidence document's path, from ``BASECRADLE_ROUTER_EVIDENCE_FILE``.

    Optional, defaulting to :data:`~basecradle_router.evidence.DEFAULT_EVIDENCE_FILE`.
    Setting it to the literal ``"none"`` (or an explicit empty value) disables
    persistence entirely and keeps evidence in memory for the process's lifetime —
    the escape hatch for a laptop or throwaway run, never for the fleet box, where a
    ledger that resets on restart would report every proven capability as
    never-proven after a deploy.
    """
    env = os.environ if env is None else env
    raw = env.get(_EVIDENCE_FILE_VAR)
    if raw is None:
        return DEFAULT_EVIDENCE_FILE
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        return None
    return stripped


def load_retry_path(env: Mapping[str, str] | None = None) -> str | None:
    """The waiting retries' file, from ``BASECRADLE_ROUTER_RETRY_FILE`` (#527).

    Optional, defaulting to :data:`~basecradle_router.retry.DEFAULT_RETRY_FILE`. The
    literal ``"none"`` (or an empty value) keeps the retries in memory, for a laptop or a
    throwaway run, exactly as :func:`load_evidence_path` does; never on the fleet box,
    where a restart would then drop every delivery waiting to be tried again.
    """
    env = os.environ if env is None else env
    raw = env.get(_RETRY_FILE_VAR)
    if raw is None:
        return DEFAULT_RETRY_FILE
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        return None
    return stripped


def load_control_socket(env: Mapping[str, str] | None = None) -> str | None:
    """The operator's control socket, from ``BASECRADLE_ROUTER_CONTROL_SOCKET`` (#570).

    Optional, defaulting to :data:`~basecradle_router.control.DEFAULT_CONTROL_SOCKET`, inside
    the unit's ``RuntimeDirectory=``. The literal ``"none"`` (or an empty value) opens no
    socket, for a laptop or a throwaway run: ``discard-wakes`` then cannot reach the daemon,
    and nothing else changes.
    """
    env = os.environ if env is None else env
    raw = env.get(_CONTROL_SOCKET_VAR)
    if raw is None:
        return DEFAULT_CONTROL_SOCKET
    stripped = raw.strip()
    if not stripped or stripped.lower() == "none":
        return None
    return stripped


def load_github_trusted_actors(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The github route's allow-list of actors permitted to trigger a wake.

    Read from ``BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS`` as a comma-separated
    list of GitHub logins: the founders' accounts and the capital bot, never a
    captain's bot, which the github route trusts only as the sender of its own merge
    (``deploy/README.md`` carries the box's value). It is **required** and must be
    non-empty: this is a security control, so a deployment that forgets it fails
    loudly at startup rather than silently disabling the gate.

    It also **refuses a captain's bot** (#369). The star — no captain's label or comment
    wakes another — rests on this list alone, so a captain bot listed here would let
    every captain's comment wake every other, and no delivery would say so. A captain's
    bot is known by its shape (:data:`_CAPTAIN_BOT_LOGIN`), not by this box's registry,
    so a laptop builder's bot, which no box registers, is refused too. Matched
    case-insensitively, as the route reads the list.

    Source-specific config, so it lives on the github route (via the composition root),
    not on the source-agnostic core :class:`Config`.
    """
    env = os.environ if env is None else env
    raw = env.get(_GITHUB_TRUSTED_ACTORS_VAR)
    if not raw:
        raise ConfigError(
            f"{_GITHUB_TRUSTED_ACTORS_VAR} is required "
            "(comma-separated GitHub logins of trusted fleet actors)"
        )
    actors = _split_csv(raw)
    if not actors:
        raise ConfigError(f"{_GITHUB_TRUSTED_ACTORS_VAR} is set but lists no actors")
    captains = sorted(actor for actor in actors if _CAPTAIN_BOT_LOGIN.fullmatch(actor))
    if captains:
        raise ConfigError(
            f"{_GITHUB_TRUSTED_ACTORS_VAR} lists a captain's bot ({', '.join(captains)}), "
            "which would let any captain's comment wake another; the github route trusts a "
            "captain's bot only as the sender of its own merge"
        )
    return actors
