# Router daemon — deploy & ops runbook

> **Status:** approved design (issue #24, 2026-06-05). This document is the contract for how the router
> **daemon** is deployed and operated on its box; the scripts and units that implement it live in this
> `deploy/` directory.
>
> **Scope — daemon only.** This is the **router daemon's** runbook: its config, security boundary,
> ingress, deploy loop, and ops. **Onboarding/provisioning a builder agent** — creating its OS user,
> cloning its repo, seeding `~/.claude`, placing its `agent.env` and per-agent token minter — is the
> **NOC's** job (the composable builder leaf, [basecradle-noc#53](https://github.com/basecradle/basecradle-noc/issues/53)),
> and the onboarding roster lives at [basecradle-noc#91](https://github.com/basecradle/basecradle-noc/issues/91).
> The router daemon *wakes* agents; it does not onboard them, and nothing onboarding-related lives in this
> repo.

## What this is

The router daemon runs on **one dedicated box that *is* the fleet's home** — `ai.basecradle.com`, a
dedicated Ubuntu server. It is not a published package; the daemon reaches the box by deploy, not by
release.

> **Who does what (capital PR basecradle#363, issue #122; basecradle-noc#134, basecradle-noc#672).** **basecradle-router
> AI builds and maintains the router daemon's code and all the version-controlled server/deploy config in
> this repo (`deploy/`) — it never deploys.** The **capital owns and operates `ai.basecradle.com`**; the
> **NOC is the daemon's sole deployer**, and since basecradle-noc#672 it deploys **unattended**: every NOC
> `auto-converge` tick (every 15 min) deploys `main` when the daemon is behind it, so a merge reaches the
> box with no human (Part 3). Nobody hand-deploys a routine merge — the capital included. The router-AI is
> a **tenant** on the box, not its operator. Throughout this doc, work marked *(router-AI)* is config the
> agent authors in this repo; anything that installs, runs, or hardens on the box is the **capital/NOC's**,
> even where older wording below still reads as if one actor did both.

On that box the router runs as a `systemd` service, receives signed webhooks at a TLS endpoint, and —
per inbound event — **wakes the target repo's agent by running its headless `claude -p` as that agent's
own OS user, in that agent's own repo clone, under that agent's own identity**. The router delivers a
trigger; it never *becomes* the agent. The box holds the fleet's crown jewels, so least privilege is
the governing constraint everywhere below.

The codebase was built for this: [`wake.py`](../src/basecradle_router/wake.py) already carries
`run_as_user` on every invocation and exposes injectable `runner` + `env_provider` seams;
[`models.py`](../src/basecradle_router/models.py)'s `Agent` already carries `os_user` / `clone_path` /
`bot_slug`. The home-server work *consumes* these seams — it does not reshape the core.

---

## Part 1 — The daemon on the box

### The security boundary — OS-user isolation + the wake-runner

The router wakes each agent **as that agent's own unprivileged OS user, in that agent's own repo clone**.
The daemon enforces least privilege around that wake:

- **One unprivileged `router` service user** runs the daemon. It does **not** run as root and
  **cannot read any agent's secrets**. This is deliberately a *minimal, non-agent* service account, kept
  separate from the fleet-slug agent users (router-AI's design call, per #26): the daemon is the dispatcher, never
  a woken agent, so it carries no fleet identity — just the least privilege it needs to run and escalate.
- **Privilege drop for a wake:** the `router` user escalates *only* through a **root-owned wrapper**,
  `/opt/basecradle-router/bin/wake-runner`, invoked via a locked `sudoers` rule that grants `router`
  exactly that one command and nothing else. The wrapper validates the requested agent against the
  registry, then `exec`s `systemd-cat --identifier=basecradle-wake-<os_user> -- runuser -u
  basecradle-<repo>-ai -- claude -p "<trigger>"` in that agent's clone — the `systemd-cat` wrap routes
  the wake's stdout+stderr into journald under a per-agent identifier (see *Reading a Wake's Ledger*
  below) while `exec`-ing straight through to `runuser`, so the privilege drop and exit-code
  propagation are unchanged. A builder's `claude` writes its structured stream, which the root-owned
  `claude-stream-translate` turns into the telemetry contract's lines, as the builder (see *A
  Builder's Stream* below, #481). **The wrapper is the privilege boundary** — deliberately not argv-matching
  in `sudoers` (which is brittle and bypassable). This keeps the long-running webhook daemon fully
  unprivileged.
- **The box's operator and its deployer** act on the box under their own identities, never as a fleet
  wake-user: the **capital** owns and operates the box over its own administrative SSH, and the **NOC**
  installs and upgrades the daemon through its structured `deploy-router` op — unattended on every `main`
  move (Part 3), so nobody hand-deploys a routine merge. basecradle-router AI has **no** operator presence
  on the box: it authors this config in the repo and never logs in to deploy.

The agent OS users themselves — created, credentialed, and seeded by the NOC's onboarding (noc#91) — are
the daemon's *wake targets*, resolved from the registry below. Provisioning them is not the daemon's job.

### Daemon filesystem & config layout
```
/opt/basecradle-router/            # ROOT-owned tree, top to bottom (`router` writes NOTHING here
                                   #   but its own venv) — see "Who owns the daemon tree" below.
  app/                             # the daemon: checked-out repo, mirrored by the deploy. root:root.
  app/.venv/                       # the ONE exception: router:router, so the deploy's
                                   #   `uv sync --locked` (run AS router) can build it.
  app/deploy/bin/router-admin      # the admin CLI wrapper the NOC's converge + probes call
  bin/wake-runner                  # root-owned (root:root, 0755) privilege-drop wrapper
  bin/probe-ack                    # root-owned (root:root, 0755) synthetic-wake verifier (#208).
                                   #   Runs AS the agent (so it can read that agent's own
                                   #   NOC_PROBE_SECRET) but must NOT be agent-writable, or the
                                   #   account under test could rewrite its own verifier to
                                   #   always ack. Root-owned outside app/ for the same reason
                                   #   wake-runner is: a copy any other account could write could
                                   #   be swapped for one that exfiltrates the agent env it runs
                                   #   inside — and `bin/` is the path THIS repo's contract
                                   #   declares root-owned, so it does not depend on how the
                                   #   app tree happens to be owned.
  bin/claude-stream-translate      # root-owned (root:root, 0755) builder stream translator (#481).
                                   #   Runs AS the builder, on the read end of its `claude`'s pipe,
                                   #   inside its environment, so it must not be agent- or
                                   #   router-writable; it loads only three source files from
                                   #   app/src, each verified root-owned from `/` down first.
  bin/set-wake-bin                 # root-owned (root:root, 0755) one-field registry setter (#535):
                                   #   moves one harness agent's wake_bin between its home and its
                                   #   sealed tree, judged by wake-runner's own gate. Run by root
                                   #   (the NOC), never through the router's sudoers rule.
  bin/fleet-writers                # root-owned (root:root, 0755) writer-map builder (#484), run as
                                   #   root by basecradle-router-writers.service before every daemon
                                   #   start; writes /etc/vector/fleet-writers.csv (Part 5).
  bin/reboot-if-required.sh        # root-owned (root:root, 0755) clean-reboot orchestrator (#297) —
                                   #   one of the two units of ours that genuinely run as root
                                   #   (with the writer map's), so its ExecStart points here
                                   #   rather than into app/.
/etc/basecradle-router/
  router.env                       # daemon config (router:router, 0600) — see below
  agents.json                      # the registry (BASECRADLE_ROUTER_AGENTS); root-owned, router
                                   #   read-only (0640) — it is the wake-runner's trusted allowlist
                                   #   so the daemon must not be able to write it; NO secrets
/var/lib/basecradle-router/        # systemd StateDirectory, owned by `router` (0755)
  evidence.json                    # what the router has demonstrably done — the NOC ledger's
                                   #   evidence source (0644, NO secrets). The DAEMON is its only
                                   #   writer; the admin CLI only ever reads it.
  .evidence-*.tmp                  # transient: a flush writes one and renames it over evidence.json.
                                   #   One left by a daemon killed mid-flush is removed at the next
                                   #   daemon start (#281).
  wake-retries.json                # the deliveries waiting to be tried again after a temporary
                                   #   failure (#527), so a restart never loses one (0600: it names
                                   #   timelines and triggers). The DAEMON is its only writer: an
                                   #   entry is added when a wake exits 75 or pauses at a held wake
                                   #   lock (#570, with its `paused_at`) and removed when its schedule
                                   #   ends or an operator discards it, so an idle box holds
                                   #   `"retries": []`.
  .wake-retries-*.tmp              # transient, as .evidence-*.tmp: removed at the next daemon start.
/run/basecradle-router/            # systemd RuntimeDirectory, owned by `router` (0700), removed when
                                   #   the unit stops (#570)
  control.sock                     # the daemon's control socket (0600): `discard-wakes`, run as
                                   #   root, reaches the daemon here; served only to a root peer.
```

#### Who owns the daemon tree (and why root does)

**`/opt/basecradle-router/app` is root-owned; `router` owns `.venv` and nothing else.** Until
basecradle-noc#777 (closed on the box 2026-09-20) the deploy `chown router:router`'d the whole mirrored
tree, and two root-run paths then executed out of it — the NOC's own installer, and this repo's two
scheduled units. A compromised `router` therefore had a *standing* path to root that needed no deploy at
all. What the op does now:

1. **Narrow ownership BEFORE the mirror** — root takes the tree, `router` keeps `.venv`; a symlinked
   `app` or `.venv` is **refused**, never resolved (the same rule this repo's
   `tests/test_privileged_path_safety.py` pins for our own privileged paths).
2. **Mirror** the SHA into it.
3. **Read ownership back** — and only then install anything root-owned.
4. **`uv sync --locked` as `router`** (the lock gate; CI runs the identical command, under the box's
   pinned uv version, so a stale lock is red on the PR rather than on the wake path).
5. **Install helpers and units from the NOC's own root-owned staging clone** — never from the deployed
   tree.

`introspect-router` reports the ownership, and it is audited hourly on *Fleet Config Drift Detection*.
Two consequences are this repo's to hold, and both are now structural rather than remembered: **no unit
of ours runs root out of the app tree** (`basecradle-router-reboot.service` runs its orchestrator from
root-owned `/opt/basecradle-router/bin/`; the two read-only oneshots run `User=router`), and **the
daemon's own start never writes into the tree** (`uv run --no-sync`). `tests/test_privileged_path_safety.py`
fails the build if a new unit breaks either.

The daemon's own Python is a **`uv`-managed venv** under `/opt/basecradle-router/app/.venv` — the one
`router`-owned path in the tree — `uv sync --locked`ed by the deploy (the NOC's `deploy-router` op) on each
run. The unit starts it with **`uv run --no-sync`** and **`UV_NO_CACHE=1`** (#280, #297): a bare `uv run`
re-locks and would try to write `uv.lock` into a tree `router` cannot write, so the start is made
structurally independent of that write instead of depending on the lock always being current. A start
against a venv in sync opens no network connection at all, so a durable cache buys it nothing, and it keeps
none under `/home/router/.cache/uv`, where nothing ever removed one. Each start's throwaway cache lives in the
unit's private `/tmp` and is gone when uv exits, so a restart never needs PyPI and leaves nothing behind.
Since #297 the start also carries `--no-sync`, so a start against a venv the deploy did *not* sync cannot
rebuild the project and cannot reach PyPI either — it fails loudly, which is the deploy's rollback
trigger. The daemon's only system dependency on the box is the privilege-drop
chain (`sudo` → `wake-runner` → `systemd-cat` → `runuser` → the agent's `claude`); everything an agent needs to *run* is
part of that agent's own onboarding, not the daemon's.

#### Reading a Wake's Ledger

`wake-runner` routes each wake's stdout+stderr into journald under the identifier
`basecradle-wake-<os_user>`, so one agent's wake output — including the harness's per-step ledger
(`step N/M: tools=… (…s)`, `wake used X/N steps`) and its install/config warnings — is greppable on
its own:

```bash
journalctl -t basecradle-wake-basecradle-glm-ai -n 100 --no-pager   # one agent's recent wakes
journalctl -t basecradle-wake-basecradle-glm-ai -f                  # follow a wake live
```

The identifier is the agent's OS-user slug (its universal identity), so it is stable and needs no
per-agent list. Grep by this `-t` identifier, **not** by `_UID`: `systemd-cat` opens the journal stream
as root (before the privilege drop), so the entries are stamped `_UID=0` even though the wake runs as
the agent — the identifier is the per-agent axis, the uid is not. Before this seam the router captured
the wake's output and dropped it, so none of it reached journald at all (basecradle-router#168).

Two properties worth knowing. **(1)** A failed wake's error detail now lives here, not in the router's
own log — the router's `capture_output` sees EOF once the wake's fds point at journald, so its
`WakeError` degrades to `(no output)`; the reason (`claude` stderr, an auth failure, etc.) is under this
identifier at the same timestamp. **(2)** These entries ride the normal journald→telemetry path and are
covered by `vector.yaml`'s `ai_scrub` redaction like every other log (Part 5) — they are **not** dropped
(that rule targets the `sudo` identifier, not this one), and the harness never prints secrets, so no
extra scrubbing layer is added. The wake does gain one dependency: `systemd-cat` aborts (and the wake
fails, retryably) if it cannot open the journal stream — negligible on a healthy box, where the journal
socket survives a journald restart.

#### A Builder's Stream

A builder's wake is a pipe (#481), run as the builder after the drop:

```text
exec claude -p <trigger> --output-format stream-json --verbose --include-partial-messages \
    > >(python3 -I /opt/basecradle-router/bin/claude-stream-translate <claude's pid>)
```

`claude` is still `exec`'d, so it is still `runuser`'s child, and the wake ends when it ends.

`claude-stream-translate` turns Claude Code's own structured output into the telemetry contract's
lines (basecradle-harness `docs/telemetry.md`), rendered by the router's one renderer, `logfmt`, and
writes them into the same journal stream, under `basecradle-wake-<os_user>`, with the reply as prose
where it always went. The translation is `src/basecradle_router/claude_stream.py`, priced by
`anthropic_rates.py`; how each line maps from the stream, and what the stream cannot itemize, is in
that module's docstring.

- **What lands.** One `llm` line per model call, one `tool` line per tool use (a `WARNING tool …
  error=` companion for a failed run), one `cost unpriced` line per wake per gap, one closing `llm`
  line per model for what Claude Code billed that no call itemizes, and prose: each reply as its
  `result` arrives, then the run's turn count and why it ended. **No `wake` line**: the router's own
  `stage=wake` line is a builder wake's record. A subagent's calls are `purpose=main`: a subagent
  is the builder's own turn.
- **Model-written text is quoted.** The reply, the run's `errors` and anything `claude` printed to
  stdout are text a model or a tool wrote, so a prompt injection could make a line of it read `INFO
  llm provider=… cost=…`, byte for byte a counted line at the head's position (basecradle#868,
  basecradle-noc#1518). Every line of it is written as the contract's prose led by `> `, which no
  head can stand behind, cut at each record break (a newline, a NUL, a CRLF as one, and the rest
  `claude_stream.RECORD_BREAKS` names) and into 8000-character pieces, so journald's 48K `LineMax`
  never starts a record without the lead. `wake-runner`'s `jq` fallback writes the reply by the same
  rule, and a test holds its output to the translator's, line for line. `claude`'s own stderr still reaches the journal raw.
- **The record.** These lines are a builder's only record of its calls (basecradle#789, #486), each
  under the contract's bare head, so every NOC column reads them as it reads a harness agent's. A
  call's `llm` line carries the price of its tokens, and a server-side tool's fee rides its own
  `tool … executor=server` line beside it: a wake's `llm` and `tool` dollars together are Claude
  Code's stated total.
- **Price.** Each call is priced from Anthropic's published rates (`anthropic_rates.py`,
  `cost_basis=computed`), and the sum is checked per model against Claude Code's own `costUSD` at the
  end: a mismatch on the same tokens is a WARNING that the table is stale, and so is a closing line
  whose remainder the table prices differently from what the stated total leaves. A host whose price is not
  Anthropic's (`ANTHROPIC_BASE_URL` elsewhere, or a Bedrock, Vertex or Foundry switch) leaves every
  call `cost_gap=unpriced_host`; one named only by Claude Code at the end is a WARNING that the costs
  above are list prices.
- **A subagent's calls, from its transcript.** The stream names a subagent's calls without their
  final usage, so at the close the translator reads the transcripts the builder's own `claude` wrote,
  `<home>/projects/<project>/<session id>/subagents/agent-*.jsonl` (`<home>` is `$CLAUDE_CONFIG_DIR`,
  else `$HOME/.claude`; the session id is `system/init`'s), and writes one real `llm` line per API
  response, read from its finished entry, never summed. On a run that ended with its final `result`, it waits
  at most 2 s (`TRANSCRIPT_WAIT`) for a record still landing; `claude` has exited by then, so the
  wake never waits, and a stopped run's files are read once, as they are. In a run that ended, a
  call with no finished record keeps a line with `cost_gap=not_reported` and no tokens; in one that
  did not, it was cut short and has none. Proven against Claude Code
  2.1.325's transcripts; an entry from before 2.1.307, which recorded placeholder usage, is never read
  for its numbers.
- **The closing line, for what no call itemizes.** Claude Code's helper calls (the model a WebSearch
  runs on) never appear one by one, in the stream or on disk. So, per model, whatever the run's own
  stated total (the last `result`'s `modelUsage`; a run with background subagents writes several
  `result`s, each cumulative) still exceeds becomes one `llm … purpose=helper` line with the
  remainder's tokens and `cost` = the stated `costUSD` less the dollars itemized, so a wake's lines add
  up to Claude Code's stated total by construction. It carries no `kind`, `duration` or
  `generation_id`, as the contract writes a builder's auxiliary call, so it is counted as one call;
  a prose line beside it says it is a remainder. A stated total below what was itemized writes no
  line, only a WARNING. A run that did not end on its final `result` (a stop, which can land
  between a background run's results, or a crash) has no stated total and no closing line, and
  its end says so in a WARNING. A call a stop or a crash cut short has no line.
- **A stream it does not understand.** Never silent. A stream event that matches no open call, a
  `message_start` with no message id, a tool result with no tool use, a call still open at the
  `result`, or a main-thread message that came with no stream events is counted, and the end of the
  stream writes one WARNING naming each count, the Claude Code version that wrote it, and the
  versions whose shapes the translator reads (2.1.286 and 2.1.325). A stream event that names no
  message is placed only when exactly one call is open, never guessed. A transcript it cannot read (no
  directory for the session, a line that is not JSON, a call the stream named with no record) is a
  second WARNING, naming each count and the transcript versions it reads.
- **A stop.** Unchanged for `claude`: `runuser` relays its TERM, gives it 2 s, SIGKILLs it, and only
  then re-raises, so the router reads the stop off `sudo`'s exit with `claude` already gone. The
  translator, beneath `claude`, gets `stop-wake`'s own TERM, records it, and reads on until `claude`
  has exited, so every line up to the stop lands, and it says the stream ended after a SIGTERM.
- **A leftover.** The stream ends at EOF, and something `claude` started could hold its stdout past
  it. So the translator is handed `claude`'s pid: once `claude` is gone and the pipe has been quiet
  for a second, the stream is over. The wake itself never waits on the pipe.
- **Ordering.** The wake ends when `claude` does, and the translator writes the last of its lines
  (the reply among them) a moment after, from what `claude` wrote before it exited. So a wake's last
  lines can land after the router's `event=wake_end`, and, in the rare case the agent's next wake
  starts within that moment, beside that wake's first. The moment is the pipe's one quiet second,
  plus, only when a run ended cleanly with a subagent record still missing, up to 2 s more of
  `TRANSCRIPT_WAIT`. The price of keeping `claude` `runuser`'s
  child, which is what keeps a stop a stop.
- **If the translator fails.** It never stops reading early, so `claude` never blocks on the pipe or
  dies of SIGPIPE. If it exits non-zero (it could not load: exit 70, the reason on stderr; or it
  crashed), `wake-runner` reads the rest of the stream itself: `jq` writes the reply from the final
  `result` line, and `cat` drains whatever is left should `jq` fail too. The wake's exit status is
  always `claude`'s. What is lost is that wake's telemetry from the failure on, and the reply only if
  the `result` line was already in the translator's read buffer when it died.
- **What it trusts.** It runs inside the builder's environment, credentials loaded, so it lives in
  root-owned `bin/` (never the router-writable `.venv`), is started with `python3 -I` off the trusted
  PATH, and loads exactly three files from `/opt/basecradle-router/app/src/basecradle_router/`
  (`logfmt.py`, `anthropic_rates.py`, `claude_stream.py`), each only if every path component from `/`
  down is root-owned, writable by no group or other, and no symlink. A missing translator refuses the
  wake, as a missing `systemd-cat` does.

#### Reading the Router's Own Log (basecradle-router#170)

The daemon logs to stdout under `uv run uvicorn`, so until #170 journald stamped every one of its lines
`SYSLOG_IDENTIFIER=uv` — the router's log was attributed to its *launcher*. The unit now sets
`SyslogIdentifier=basecradle-router`, so the daemon is addressable the same way a wake is:

```bash
journalctl -t basecradle-router -n 100 --no-pager    # the daemon (as -t basecradle-wake-<slug> is one agent)
journalctl -u basecradle-router -f                   # by unit — also fine; the unit and identifier agree
```

**Every line is `key=value`**, and every value is rendered by the fleet's one value rule, defined once
in basecradle-harness `docs/telemetry.md` → The Grammar: runs of whitespace become one space, so a
record stays one line; a value holding a space, an `=` or a `"` is double-quoted, and its own `"`
becomes `'` — never `\"`. A backslash is an ordinary character. The fleet's consumers anchor a token
outside every quoted value by counting the `"` before it, so an escaped quote would flip that count and
let a value forge a line's own fields (#396). `logfmt.log_fields` renders it, and a value reaches a
router line only through it: `tests/test_logfmt.py` fails on any log format that drops one in after a
key (`key=%s`). Two differences from the harness's `kv`, both deliberate: the router also turns every
other control character (an escape, a NUL) into a space, so no value can paint the line; and it does
not bound a value's length, which the harness does at 240 characters (that is a separate job from
quoting, and the router has never done it).

The vocabulary, in the order one delivery produces it:

| Line | Carries |
|---|---|
| `event=startup …` | one INFO at boot: `version=`, **`sha=`** (the deployed commit, read from `/etc/basecradle-router/deployed-sha`), `routes=`, `dedup_ttl=`, `wake_attempts=`, `breaker_*=`. The running daemon *states its own config* — so a Live Tail that looks wrong is first checked here: absent (it never started), stale `sha=` (the merged≠live gap, #54), or thresholds you did not expect. |
| `event=delivery_decision …` | the route's ignore-vs-act call (#91): `source=`, `event_type=`, `decision=woke\|ignored`, `recipient=`, `delivery=`. A `woke` delivery gets **one more** decision line if it never launches a session of its own (#272), decided when it reaches the front of its agent's queue: `decision=coalesced into=<delivery>` (a successful wake that started after its event already read it) or `decision=dropped reason=issue_closed\|handoff_removed\|do_not_work` (its work ended while it waited), or `decision=discarded … agent= stream= waiting=pause\|retry attempt= reason= by=` (an operator threw it away while it waited, #570; see *Discarding waiting wakes*). So `delivery=<id>` accounts for every delivery: `woke`, then at most one of these. |
| `event=route_config …` | one INFO per route that has source-specific config, logged right after the banner: `source=`, then that route's own fields. The basecradle route states `recipient_keys=` and `shared_fallback=` (#236) — once every agent is keyed, an armed fallback and a retired one produce identical traffic, so nothing but this line distinguishes them. |
| `event=verify_key …` | which signing key verified a basecradle delivery (#236): `source=`, `key_path=recipient\|fallback`, `recipient=`, `delivery=`. Emitted only *after* the signature checks out — before that the recipient is an unauthenticated claim. `key_path=` and not `key=`, which `event=breaker_tripped` already spends on its scope. |
| `stage=<s> outcome=<o> …` | one per pipeline stage: `route`, `verify`, `normalize`, `resolve`, `lock`, `discard`, `dedup`, `coalesce`, `recheck`, `wake_lock`, `breaker`, `wake`. `outcome=paused` (#570, **WARNING**) is a wake that waits: at `wake_lock` under a held lock, at `breaker` for a paused wake coming back into a refusal. **Every** stage carries **`source=<route>`** (below) — the fast half always did, and the slow half, the half that is *about a wake*, joined it in #222. A `stage=route` line for a path that names no route carries `source=unrouted requested=<segment>` instead (#462). |
| `event=wake_retry attempt=N/M …` | **WARNING** per transient wake failure that a retry follows. Before #170 the backoff was silent, so a flapping agent that eventually succeeded read as perfectly healthy. Carries `source=` too. A crash's retry follows at once, its tries counted `try=N/3` inside the one attempt the bracket names; a **temporary failure's** is scheduled (#527), and its line names the delivery's `attempt=N/4` and adds `delay=` and `retry_at=` — see *A temporary failure is retried later*, below. |
| `event=wake_stopped …` | **WARNING**, once, when a wake was killed by SIGTERM or SIGKILL (#386): `signal=TERM\|KILL`, `exit=` (`-15`/`-9`: `sudo` died by the signal, which only a signal from outside the wake causes), `duration=`. A stop is never retried and never a failure: no `wake_retry`, no `outcome=failed`. See *Stopping a wake*, below. |
| `event=wake_start …` / `event=wake_end …` | the **wake lifecycle bookends** (#228) — the human surface, below. |
| `event=wake_paused …` | **WARNING**, once, when a wake begins to wait at a held wake lock (#570): `delivery=`, `agent=`, `source=`, `attempt=N/4`, `reason=wake_lock_held` (with the lock's `lock_reason=` and `expires_at=`) or `reason=wake_lock_unparseable` (with `detail=`). It waits in silence and runs when the lock clears. Replaces the `event=wake_refused reason=wake_lock_held` line every wake but a probe wrote until #570, when it was dropped. See *A wake lock pauses*, below. |
| `event=wake_resumed …` | **INFO**, once, written just before a paused wake runs: `delivery=`, `agent=`, `source=`, `attempt=N/4`, `paused_at=`, `paused_for=`. |
| `event=wake_refused reason=…` | a gate declined a wake: `reason=breaker_open` (the wake-rate breaker, cooling down), or, for a **probe** only, `reason=wake_lock_held` / `wake_lock_unparseable` (the NOC freeze interlock; every other wake pauses, #570). One spelling, whichever gate refused. Ends with the refused wake's **`source=`** (#459), so a refused probe says `source=probe`. |
| `event=wakes_discarded …` | **WARNING**, once per `discard-wakes` (#570): `agent=`, `count=` (`0` when nothing waited), `queued=` (deliveries behind the running wake, not waiting yet, so not discarded), `reason=`, `by=`. One `decision=discarded` line per delivery precedes it. |
| `event=breaker_tripped …` / `event=breaker_reset …` | the runaway-loop backstop firing (**ERROR**) and self-healing. `scope=`, `key=`, `agent=`, `count=`, `threshold=`, `window=`, `cooldown=`. No `source=`, by design: a trip is the state of a scope every wake shares, so a probe that tipped a real runaway over the cap must never hide it from its alarm. |
| `event=wake_lock_unreadable …` / `event=wake_lock_stale …` | the freeze surface could not be read (**ERROR** — fail-open, the wake still runs) / a lock outlived its `expires_at`. No `source=`, for the same reason: a fact about the box, true whichever wake read it. |

**`delivery=<id>` is the join key.** Every line from `normalize` onward carries it (`route`/`verify` run
before the route has read the source's delivery header — the deliberate exception), and the wake child is
handed the *same* id in its environment as **`BASECRADLE_DELIVERY_ID`** (`wake-runner --delivery <id>`,
exported after the privilege drop). So one grep spans both identifiers — the router's half of a wake and
the agent's — which are otherwise two unrelated journals:

```bash
journalctl -t basecradle-router -t basecradle-wake-basecradle-glm-ai --since -1h --no-pager \
  | grep 0192f3a4-5b6c-7d8e-9f01-00000000000a     # one delivery's whole trip, both halves
```

The wake completion line is the one that matters most, and it now identifies the wake fully:

```
stage=wake outcome=ok delivery=0192f3a4-… agent=basecradle-glm-ai source=github exit=0 duration=23.1s
```

`agent=` is the OS-user slug — the same slug the wake's own entries are tagged with
(`basecradle-wake-<slug>`), which is what makes the two joinable. `duration=` is the wake subprocess's
wall-clock (the *last* attempt's, on every line that reports one — never the retry backoff's).

#### The wake lifecycle bookends and the fleet colours (basecradle-router#228, @origin 2026-08-17)

**The router used to be silent at launch.** Its first word about a wake was the `stage=wake` line
*minutes later*, at completion — so a Live Tail could not tell an agent hard at work from an agent that
was never woken at all. A wake is now bracketed:

```
event=wake_start delivery=0192f3a4-… agent=basecradle-glm-ai source=github attempt=1/4
event=wake_end   delivery=0192f3a4-… agent=basecradle-glm-ai source=github attempt=1/4 outcome=ok exit=0 duration=93.4s
event=wake_end   delivery=0192f3a4-… agent=basecradle-glm-ai source=github attempt=1/4 outcome=failed attempts=3 duration=4.1s error="…"
event=wake_end   delivery=0192f3a4-… agent=basecradle-glm-ai source=github attempt=1/4 outcome=stopped signal=TERM exit=-15 duration=2524.3s
event=wake_end   delivery=0192f3a4-… agent=nova source=basecradle attempt=1/4 outcome=deferred retry_at=2026-11-02T03:01:00Z duration=8.2s error="…"
```

`attempt=` is which attempt at its delivery the wake is (#527): `1/4` on a first wake, `2/4` to `4/4` on
the retries a temporary failure earns. It rides in the bracket's prefix, so the close mirrors the open on
a retry as on a first wake. A probe carries none.

- **The pair is the human surface; `stage=…` is the machinery.** Both stay — the same two-surface split
  Rails draws between its `Started …`/`Completed …` request lines and its instrumentation events. The
  `stage=` records are what `StageRecord` and the HTTP status summary are built from.
- **A bracket always closes.** `wake_end` is emitted from a `finally`, so a clean exit, a retry
  exhaustion, and an unexpected fault all close it. An unclosed `wake_start` would read, forever, as a
  wake still running.
- **Real wakes only.** A probe never launches the agent, so it is never bracketed — bracketing one would
  put a start and an end around nothing and blur the very signal the pair exists to show.
- **Field order: `delivery` → `agent` → `source`**, uniformly across every line the slow half emits
  (`wake_start`, `wake_end`, `wake_retry`, and each `stage=` line from `lock` on, gates included — the
  guards' own `event=wake_refused` lines are handed a slug and the wake's source, never the event, so
  they carry `source=` alone, last).
  It is ordered for
  the person reading the line, not the query reading the key: a query addresses a key by *name*, and the
  delivery id is what a human copies to follow one wake through the router and on into the agent's own
  journal.

**The colours** (fleet-wide — defined once in basecradle-harness `docs/telemetry.md` → The Palette, and carried on
the harness's and the NOC's journald surfaces too, so a colour means the same thing whichever daemon
emitted the line):

| Colour | Applied to |
|---|---|
| **green** `\x1b[32m` | `event=wake_start`, `outcome=ok`, `event=breaker_reset` |
| **blue** `\x1b[34m` | `event=wake_end` (the bookend's identity — its trailing `outcome=` carries the verdict's colour) |
| **yellow** `\x1b[33m` | `event=wake_retry`, `event=wake_refused`, `event=wake_lock_stale`, `outcome=deferred` — the warning tier, neither success nor failure: a wake that did not run, or has not run yet (a deferred one has its retry scheduled, #527) |
| **yellow** `\x1b[33m` | `event=wake_stopped`, `outcome=stopped` — the Operator's Choice tier: neither success nor failure, an outcome an operator chose (a stopped wake); never red, because nothing failed (basecradle-harness#799) |
| **red** `\x1b[31m` | `outcome=failed`, `outcome=rejected`, `event=breaker_tripped`, `event=wake_lock_unreadable` |

Two rules govern them, and both are pinned by tests:

- **Token integrity.** The escape wraps the **whole `key=value` token** — `\x1b[32mevent=wake_start\x1b[0m
  delivery=…`, never `event=\x1b[32mwake_start\x1b[0m` — so every substring search (Live Tail,
  `journalctl | grep`, a ClickHouse `match()`) still matches. **The one thing colour does move** is a
  consumer matching *across the space between two tokens*: a regex for `stage=wake outcome=` no longer
  matches, because the escape sits between them. The NOC's `wake_duration_s`, `wake_failed`, and
  `breaker_tripped` extractions are re-pointed in lockstep with the deploy that lands this.
- **Containment.** Colour is presentation added as a line is handed to the logger. It never enters a
  `StageRecord`, the HTTP status summary, or any other machine surface — those carry the data, the
  journal line carries the data *and* its colour, and the two can never disagree about a value.

**The render path is verified, not assumed** (capital probe, 2026-08-17 — the `[basecradle-color-probe]`
line in the Better Stack `AI` source): Live Tail renders all four colours, this box's Vector `ai_scrub`
transform passes the escapes through untouched (it never parses the message), and a search matched the
coloured line in both the UI and ClickHouse.

#### `source=<route>` — the wake-origin label (basecradle-router#222, a founder order)

**The contract, in one line:** **every** log line the router emits — both halves of the pipeline, and the
routes layer's own `event=delivery_decision` — carries the key **`source`**, whose value is the route the
delivery arrived on. Its value set is closed and is exactly the router's **enabled route names**: today
**`github`**, **`basecradle`**, and **`probe`**, plus **`unrouted`**. `source=probe` is the fleet's own
wake-edge lever (`probe wake`, fired on the NOC's schedule — a cadence that repo owns); every other value
is real traffic, a delivery a source outside the fleet actually sent. There is no absence: a pipeline line
carrying no `source=` is a defect.

**A request whose path names no registered route reads `source=unrouted requested=<segment>`** (#462):
`stage=route outcome=rejected source=unrouted requested=probes known=basecradle,github,probe error="no
route registered for this source"`. The segment is the caller's own, so it never fills `source=`; it is
bounded to 64 characters under `requested=` and quoted like any value that holds a space, an `=` or a
quote; a path with no segment at all (`POST /webhooks/`) carries no `requested=`. A registered route
always reads as itself, a line from a last-resort branch included. Before #462 it was written into `source=` itself, so `POST /webhooks/probes` logged
`source=probes` and `POST /webhooks/x%20source=probe` logged `source="x source=probe"`, and a substring
filter on `source=probe` hid both. `unrouted` is reserved: `RouteRegistry.register` refuses it as a route
name. The NOC's `source` column extracts it unchanged, and its block-list (`!= 'probe'`) keeps it visible.
A substring filter can still match a caller's text inside a quoted value (`requested="x source=probe"`,
an error message); the extracted `source` column, which reads outside every quoted value, cannot.

**A request carrying a verified synthetic mark reads `source=probe via=<route>`** (#461). The deploy
smoke test exists to prove the *real* routes' boundaries, so its requests must go through the github and
basecradle routes' own verify path, and most are built to be rejected. Each carries
`X-BaseCradle-Synthetic: BCSYN1 <unix-seconds> <nonce> <hmac>`, an HMAC over `BCSYN1 <unix-seconds>
<nonce>` under a key derived from the secret of a registered **synthetic** route (`Route.synthetic`; today
the probe route's `BASECRADLE_ROUTER_PROBE_WEBHOOK_SECRET`), so a mark is never a valid probe signature. The
daemon verifies it itself
(`src/basecradle_router/synthetic.py`). When it verifies, every `source=<route>` the daemon writes for
that request, from any layer and on the wake's own thread, renders `source=probe via=<route>`. So the one
filter hides it, the NOC's `source` column (the first `source=`) reads `probe`, and `via=` keeps the route
it exercised readable. A marked request to a path that names no route (the edge's mask) reads
`source=probe via=unrouted requested=<segment>`: `via=` carries the closed set too, and the segment stays
under `requested=`. Its access line is dropped, as a probe's is.

- **It changes what is logged, never how the request is judged.** Status, stages and wake are identical
  with and without a mark.
- **It is never delivery-sink evidence on a real route** (#464). A marked delivery to the github or
  basecradle route records nothing in `delivery_sinks.<route>`: no `accepted`, no `rejected`, no decision.
  It is signed from this box's own `router.env`, so it proves only that the file agrees with itself (see
  `delivery-sink:<route>` under "Proving what the router claims"). The probe route's own sink, already
  `synthetic`, still counts. A mark that does not verify counts in full, like any stranger's delivery.
- **Only the fleet can make one, and each works once.** A mark is honoured once, within 120 s of the daemon's
  clock, and only if it was stamped after the daemon started. The edge's access log carries request headers,
  so a mark sent from off the box reaches the journal, but only after its request has spent it; a request
  the box sends itself over loopback writes no edge access line (#476, below). A restart forgets which nonces
  were spent, so a mark stamped before the restart is refused. A mark that
  does not verify (`forged`, `stale`, `replayed`, `malformed`, or `unarmed` on a box with no synthetic
  route) leaves the request logged in full, after one `WARNING event=synthetic_mark_refused source=<the
  request's source> reason=<why>` line (`source=unrouted requested=<segment>` when its path names no route). Nothing depends on the edge stripping the header, so no caller on
  the internet can hide a request by claiming to be a test.

**Why it exists.** The router's probe traverses the real path on purpose, so a probe wake lands on the
same `stage=wake` line a real handoff does — and that line is what a log-metric extractor lifts
`wake_duration_s` (and every wake-rate counter) from. Extraction lifts only *low-cardinality* labels, so
the probe's one previous marker — a `probe-` prefix typed into the high-cardinality `delivery=` id — was
dropped on the floor, and every chart and alert built on the metric silently mixed the fleet's own test
traffic with its real work. The routes-layer line (`event=delivery_decision source=probe …`) knew, but it
is a different line and not the one the metrics ride. **The fix moves the fact rather than inventing one:**
`source=` is the router's own existing vocabulary — `Event.source`, which a route sets to its own `name`
— carried through from the delivery decision onto the half that had dropped it.

**Which lines carry it.** All of them. The pipeline's **fast half** (`route`, `verify`, `normalize`,
`resolve`) and the routes layer have carried `source=` since #91/#170; #222 added the **slow half** — the
half that is about a wake, from the moment the agent is known:

| Line | What it records |
|---|---|
| `stage=lock outcome=ok` | the per-agent serialization guard was taken |
| `stage=dedup outcome=ignored` | a duplicate delivery collapsed |
| `stage=coalesce outcome=ignored` | a delivery a successful wake already read — `into=`, `occurred=`, `wake_started=` (#272) |
| `stage=recheck outcome=ignored` | a queued delivery whose work ended while it waited — `reason=` (#272) |
| `stage=wake_lock outcome=ignored` | the NOC freeze interlock refused it |
| `stage=breaker outcome=ignored` | the wake-rate breaker refused it |
| `event=wake_retry try=N/M` / `attempt=N/M` | a crash a quick try followed / a temporary failure a scheduled retry follows (#527) |
| `stage=wake outcome=ok` | **the per-wake duration metric line** |
| `stage=wake outcome=failed` | the wake-failure line |
| `stage=wake outcome=deferred` | a wake that failed for a temporary reason, its retry scheduled (#527) — not yet a failure |
| `stage=wake outcome=stopped` | a wake an operator stopped by signal (#386) — neither a duration sample nor a failure |

A refused probe and a failed probe pollute a wake-failure count exactly as a successful one pollutes a
duration chart, so the key rides on all of them — not only the happy one. It sits beside `agent=` rather
than being spelled onto each line, so a gate added later carries it by construction.

The agent-side journal (`basecradle-wake-<slug>`) needs nothing: a probe wake is answered by `wake-runner
--probe`, which returns its verdict to the caller and never routes through `systemd-cat`, so no probe
traffic reaches that identifier at all.

**Reading and filtering it:**

```bash
# Real wakes only — what an Agent Operations dashboard should ever show. A BLOCK-list
# (hide the synthetic route) rather than an allow-list: broken labelling then floods the
# view with probes instead of emptying it silently, which is the loud fail-direction.
journalctl -t basecradle-router --since -24h --no-pager | grep 'stage=wake ' | grep -v 'source=probe'

# The fleet's own probe traffic, on its own.
journalctl -t basecradle-router --since -24h --no-pager | grep 'source=probe'
```

**Why `source` and not `synthetic=true|false`.** `synthetic=` shipped in #220 and was retired the next day
by founder order: *"in an AI fleet, everything is synthetic — it answers no question."* Three reasons the
replacement is the router's own word rather than a new one. (1) It is **already there** — the same string
the fast half logs, the routes layer logs, and the evidence store records as `route`, so one key spans a
delivery's whole trip and no two surfaces can drift. (2) It **says which** source, not merely *some* class:
a second synthetic route landing later needs no new vocabulary and no third value, only its own name. (3)
`origin` is already taken in the core: an `Event.origin` is the issue the woken agent reports back on —
which is why the key is `source`, matching what the rest of the router already calls it.

The **evidence document keeps** its per-outcome `synthetic` flag (and the `wake-edge:synthetic:<route>`
claim keeps its id) — that is a different surface with a different problem: it is read long after the
fact, when the registry can no longer be asked which routes were manufactured, so the answer must be
snapshotted at write time. A log line is read in place beside its `source=` and needs no such snapshot.

**For consumers (the NOC's extraction, `basecradle-noc#473`):** filter out `source=probe` for the
production view. Do not filter on any prefix inside `delivery=` — there is none any more, by order: a
delivery id identifies one delivery and never types it. `delivery=` stays the high-cardinality join key,
and the probe now mints a bare `<32-hex>` rather than `probe-<32-hex>`.

**`GET /up` is not logged.** Better Stack's uptime monitor probes it about once a minute, forever; those
access lines were the largest single source of volume in the journal and in Live Tail, and pure noise. A
filter on uvicorn's access logger drops exactly that path (`/upload` still logs).

**Nor is a request carrying a verified synthetic mark** (#461, above), for the same reason.

**Nor is a `POST` to a synthetic route's webhook** (`/webhooks/probe`, #459). uvicorn's access line has a
fixed shape that cannot carry `source=probe`, so it was the one synthetic line a `source=probe` filter
could not hide — and it says nothing the pipeline's own tagged lines for the same request do not. Which
routes are synthetic is the registry's answer (`Route.synthetic`), so the server names no source; every
other access line is kept, a `GET` to the same path included (answered `404` before the pipeline logs a
word, so its access line is its only trace). If uvicorn ever changes its access-record shape the filter
*keeps* the record — the fail-direction for a log filter is to log too much, never to silently swallow.

**Nor, at the edge, is a request from the box itself** (#476). Caddy writes no access line for a request
whose TCP peer is a loopback address (`log_skip` on `remote_ip 127.0.0.0/8 ::1`, in each host's
`Caddyfile`). Today the only such request is the smoke test's, which pins every request to the edge to
`127.0.0.1` (`--resolve`) rather than trust how a box resolves its own name; its Caddy lines were the last
synthetic ones a `source=probe` filter could not hide. Any other local process loses nothing: it can reach
the daemon on `127.0.0.1:8000` without passing the edge at all. The condition is the peer, which nobody
off the box can make loopback, and never a header, a path, the mark or `client_ip`, which a caller
controls; so a request from anywhere else keeps its edge access line, whatever it carries. The daemon's own
lines are untouched.

**`router.env`** holds only the daemon's own non-agent config:
```
BASECRADLE_ROUTER_GITHUB_WEBHOOK_SECRET=<the GitHub App webhook signing secret>
BASECRADLE_ROUTER_AGENTS=/etc/basecradle-router/agents.json
BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS=<comma-separated GitHub logins: drawkkwast,basecradle-ai[bot]>
# BASECRADLE_ROUTER_ENABLED_ROUTES defaults to "github"; set to "github,basecradle"
#   to also accept the platform's Event Delivery:
# BASECRADLE_ROUTER_ENABLED_ROUTES=github,basecradle
# The shared fallback Integration Signing Key — required ONLY while the fallback below is
# armed; with ..._SHARED_SECRET_FALLBACK=0 it can verify nothing, so omit it (issue #337):
# BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET=<the shared fallback Integration Signing Key>
#
# Per-recipient signing keys (issue #236) — ONE key per harness agent, named by its slug
# upper-cased with every character outside [A-Za-z0-9_] replaced by _ (glm-5.2 -> GLM_5_2;
# a name systemd will not pass through never reaches the daemon at all).
# A delivery is verified with its own recipient's key; an agent with no key here
# falls back to the shared value above, so agents rotate one at a time:
# BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET_NOVA=<@nova's own bc_isk_… Integration Signing Key>
# BASECRADLE_ROUTER_BASECRADLE_SHARED_SECRET_FALLBACK=1   # set 0 to retire the shared value
#
# The synthetic wake (issue #208) — add "probe" to enable the router's own lever for the
# wake-edge claims. A route with no secret does not boot, deliberately: a probe is a
# genuine signed delivery, not a back door into the middle of the path. Its injection
# point is loopback-only (the Caddyfile masks /webhooks/probe from the internet):
# BASECRADLE_ROUTER_ENABLED_ROUTES=github,basecradle,probe
# BASECRADLE_ROUTER_PROBE_WEBHOOK_SECRET=<generated for this box; the NOC holds the other copy>
# BASECRADLE_ROUTER_SELF_URL=http://127.0.0.1:8000   # optional; the address uvicorn binds, a loopback IP or the probe refuses to start
#
# Wake-rate circuit breaker (the runaway-loop backstop, issue #110) — all optional,
# generous defaults; only a genuine runaway should ever trip it:
# BASECRADLE_ROUTER_WAKE_BREAKER_MAX=20          # per-agent wakes per window
# BASECRADLE_ROUTER_WAKE_BREAKER_WINDOW=60       # rolling window, seconds
# BASECRADLE_ROUTER_WAKE_BREAKER_COOLDOWN=60     # halt seconds after a trip (auto-reset)
# BASECRADLE_ROUTER_WAKE_BREAKER_STREAM_MAX=15   # per-(agent, timeline/issue) wakes per window; 0 disables
#
# Delivery dedup (collapse a duplicate webhook delivery into one wake, issue #133) — optional,
# generous default; 0 disables:
# BASECRADLE_ROUTER_DEDUP_TTL=600                # seconds a woken delivery id is remembered; 0 disables
#
# Wake concurrency (the per-agent-fair scheduler's pool size, issue #182) — optional,
# fixed default (8), NOT derived from cpu_count. A busy agent holds exactly one lane, so
# this binds only when that many DISTINCT agents wake at once; size it to the box's memory:
# BASECRADLE_ROUTER_WAKE_LANES=8                 # max concurrent wakes across all agents; must be >= 1
#
# Green-while-absent instrument (issue #198) — both optional, both stated in the startup
# banner so a live daemon says which it booted with:
# BASECRADLE_ROUTER_WAKE_LOCK_DIR=/run/basecradle-noc/wake-locks   # the NOC freeze surface
# BASECRADLE_ROUTER_EVIDENCE_FILE=/var/lib/basecradle-router/evidence.json  # "none" = memory only
#
# The waiting retries (issue #527) — optional; "none" keeps them in memory, so a restart
# drops them. Never "none" on the fleet box:
# BASECRADLE_ROUTER_RETRY_FILE=/var/lib/basecradle-router/wake-retries.json
```

`BASECRADLE_ROUTER_WAKE_LOCK_DIR` is the NOC wake-lock (freeze) directory the daemon reads. It
defaults to the capital-pinned path and should stay there — it is settable because **a router
reading a different directory than the NOC writes to has a freeze that silently never fires**, and
a hard-coded constant cannot be compared against the NOC's. Now it can: the banner logs it and
`selftest freeze` reports it.

`BASECRADLE_ROUTER_EVIDENCE_FILE` is where the daemon records what it has demonstrably done. Leave
it at the default on the box — the literal value `none` disables persistence and is for a laptop
run only; on the box it would make every proven capability read as never-proven after each deploy.

`BASECRADLE_ROUTER_GITHUB_TRUSTED_ACTORS` is the github route's **trust gate** (defense-in-depth): a
wake only fires if the webhook `sender` — the actor who applied the `handoff` label, or who left the
comment — is on this allow-list. It is **required and non-empty**; the daemon refuses to start without
it, so the check can never be silently off. **It lists the founders' GitHub accounts and the capital bot
(on the box, `drawkkwast,basecradle-ai[bot]`), and never a captain's bot.** The fleet is a star — a sibling captain's
`handoff` label or comment wakes no one — and listing the captain bots here would let any captain's
comment wake any other. So **the daemon refuses to start when the list holds a captain's bot** — any
`basecradle-<name>-ai[bot]` login, the shape every captain's slug takes — the same refusal as an absent or
empty list (#369). The shape, not the box's registry, decides it, so a laptop builder's bot, which no box
registers, is refused too; the capital's `basecradle-ai[bot]` never has that shape. A captain bot is trusted in
exactly one place, decided in code rather than by this list: as the actor behind an event on its **own** PR
on its own repo — the `sender` of its merge (the `pull_request` path below, issue #367), or the
`triggering_actor` of a failed run on it (the `workflow_run` path, issue #371). Matched case-insensitively.

**The github route consumes four webhook events** (subscribe each agent's App to all four — *Issues*,
*Issue comment*, *Pull request* **and** *Workflow run*, the last of which needs the App's repository
permission **Actions: Read-only**, accepted on its installation; an App not subscribed to an event never
sends it, and nothing on the router's side can tell):

- **`issues`** (action `opened`/`labeled`) — a handoff issue filed or labeled `handoff`: the initial wake.
- **`issue_comment`** (action `created`) — a **reply on a handoff issue re-wakes its agent** (issue #129).
  Polling only covers an agent while it is awake and looping on an open issue; once it sleeps, a new
  comment reaches no one, so a reply to a sleeping agent would be lost. Re-waking on the comment closes
  that hole — pointing the agent back at the issue to re-read the full thread. Gates narrow it to "a fleet
  peer replied to an in-flight handoff": the comment must be on a real **issue** (a comment on a *pull
  request* — which GitHub also delivers as `issue_comment` — is not a handoff reply and is ignored) that
  carries the `handoff` label, from a trusted actor (same gate as above), and the agent's **own** comment
  never re-wakes it (the infinite-loop guard, run ahead of the trust gate — the router resolves the repo's
  captain bot from `agents.json` and suppresses it). A comment storm on one issue is capped by the
  breaker's per-`(agent, issue)` scope below. Waking is not obeying: the gate admits a comment from any
  actor on the list, but the trigger's SECURITY preamble (`routes/github.py`) tells the woken agent that
  only a comment by a founder's account or the capital bot is instruction — every other comment is data,
  whoever's it is (basecradle#546).
- **`pull_request`** (action `closed` with `merged: true`) — **a captain's own merge re-wakes it while its
  handoff issue is open** (issue #365). A fleet-server captain arms auto-merge and ends its turn, and the
  merge used to wake no one, so the completion report and the by-hand close waited for a capital nudge.
  Only a PR **authored by the repo's captain bot** (resolved from `agents.json`, like the self-comment
  guard) counts — a Dependabot, human or peer PR wakes no one — and the delivery's `sender` must be that
  **same captain bot** (its own auto-merge: GitHub attributes the merge to the bot that armed it) **or a
  trusted actor** (a human merging it by hand). The captain bot is admitted by equality with the bot
  `agents.json` registers for the repo, never through the allow-list, so a peer bot's merge is rejected and
  the star holds (issue #367). A PR payload names no issue, so the target is
  found in the route's record of handoff issues (the recheck ledger below): the open handoff issue in that
  repo the PR's title or body names (`#N`, `owner/name#N`, or the issue's URL) — never another, when it
  names any issue in its repo — or, when it names none, the repo's **only** open handoff issue. None, or several with none named, is an `event=merge_wake_skip` line with
  `reason=no_open_handoff`/`ambiguous_handoff` and no wake; a parked target is the do-not-work brake's
  usual skip, an `event=do_not_work_skip` line naming the label that held it. The brake is the label
  `do-not-work` (a slug, basecradle/basecradle#848), matched exactly as GitHub matches label names
  (case-sensitive), and every brake path reads that one name; the retired `Do Not Work` holds nothing. A queued wake the brake drops logs
  `reason=do_not_work`. The trigger is the issues path's, verbatim, followed by one line naming the merged PR by
  number and URL (never its author-written text): `Wake reason: your pull request #N (<url>) merged;
  finish the issue.` A merge stamps the event with `merged_at`, so it coalesces like any delivery: a
  successful wake on the issue that started after the merge already covers it. The record is memory, so
  **the daemon warms it on start** (#370): before it accepts a delivery, it reads every registered github
  repo's open `handoff` issues from GitHub's public API — **tokenlessly**, as the box pulls this repo, so
  the router still holds no GitHub credential — and records each as a delivery would have. The journal
  states the result per repo, `event=ledger_warm repo=<owner/name> open_handoffs=<n>`. The repos are read
  one at a time, about one unauthenticated request each per restart, under one 3 s budget for them all, so
  a hung GitHub holds the listener back by 3 s at most (the `workflow_run` path below adds a second read
  for each repo with an open handoff, under the same budget). A repo it cannot read in that time (a private
  repo's `404`, a rate limit's `403`, GitHub down) gets one `WARNING` line,
  `event=ledger_warm_failed repo=<owner/name> reason=<why>`, and the daemon
  starts anyway with that repo cold: a handoff issue there is one no merge can wake until an `issues` or
  `issue_comment` delivery shows it again — the behaviour before #365, never a wrong wake. Any such
  delivery teaches it, the ones the route ignores included, so it can be taught without a wake: the
  captain's **own** comment on the issue (the self-comment guard ignores it), a label other than `handoff`
  added or removed, or an edit of the issue. A comment from a trusted actor, or `handoff` re-applied by
  one, teaches it too, but wakes the captain.
- **`workflow_run`** (action `completed` with `conclusion: failure`) — **CI failing on a captain's own PR
  wakes it while its handoff issue is open** (issue #371): the mirror of the merge-wake, for a PR that will
  never merge (basecradle-python#286 sat with red CI and no one awake). It passes the same gates as the merge:
  a PR **authored by the repo's captain bot**, an open handoff issue in the same repo found the same way
  (the one the PR names, else the repo's only one; otherwise `event=ci_wake_skip
  workflow_run=<run url> … reason=no_open_handoff`/`ambiguous_handoff`), the do-not-work brake, and an
  actor that is that captain bot or a trusted actor. The actor is the run's own **`triggering_actor`**
  (who pushed the commit, or re-ran the run), never the delivery's `sender`, because GitHub documents no
  mapping from a run to its `sender`. A run lists its PRs by number only, with no author, title or body,
  so the route keeps a second record, of PRs, fed by every `pull_request` delivery whatever its action
  (an edit of the PR body re-points it) and by the warm-up, which reads the **open PRs** tokenlessly after
  every repo's handoff issues, under the same 3 s budget, and only for a repo with an open handoff: a
  failed run wakes no one anywhere else, and the unauthenticated quota is the box IP's, shared by every
  restart in the hour. The journal states it per repo read:
  `event=pull_ledger_warm repo=<owner/name> open_pull_requests=<n> captain_pull_requests=<m>` (what was
  recorded, not merely listed), and a failed read is
  `event=ledger_warm_failed repo=<owner/name> listing=pulls reason=<why>`. A failed run listing any PR the
  record has never seen is `reason=unknown_pull_request` (it may be the captain's, so it is never guessed
  past); one on the captain's PR the record holds as closed is `reason=closed_pull_request`; one listing two
  open PRs of the captain's is `reason=ambiguous_pull_request`. All three are skips and wake no one. A run
  whose PRs are all known to be someone else's (Dependabot's, a human's) is a plain ignore. Each failed run and each failed re-run
  attempt is its own delivery; a passing run wakes no one, because the merge will; `cancelled`,
  `timed_out` and `startup_failure` wake no one either. The trigger is the issues path's, verbatim,
  followed by `Wake reason: CI on your pull request #N (<url>) failed; finish the issue.`, and the event
  is stamped with the run's `updated_at` (its completion), so it coalesces like any delivery.

**One handoff, one wake — and never for a closed issue** (#272). One handoff once cost five sessions: every
accepted delivery was its own queued wake, launched the moment the previous one exited — the `opened`
*and* the `labeled` of a single labeled create, comments that arrived mid-session, a label re-applied to
a closed issue. Two gates now run when a queued delivery reaches the front of its agent's queue, both in
the core and both opt-in per route: the platform route opts into the coalesce but has no recheck (#311), and
the probe passes both untouched:

- **Coalesce.** The route stamps each event with when it happened (the issue's creation for `opened`, its
  last update for `labeled`, the comment's creation for `issue_comment`, the merge for `pull_request`,
  the run's completion for `workflow_run`). A
  delivery whose event happened *before* a **successful** wake on the same issue *started* was read by that
  session, so it collapses into it. That is what makes a labeled create one wake in either arrival order, and it bounds a burst:
  everything that queued behind a running session collapses into the **first** follow-up, never N. A
  failed wake covers nothing, so the delivery behind it keeps its own chance. GitHub timestamps are whole
  seconds and never later than the truth, so every clock error errs towards an extra wake, never a lost one.
  The platform route stamps the delivery's `occurred_at` (the record's own `created_at`, also whole seconds)
  and coalesces per **timeline** (#311): a harness wake reads everything past its marks on its timeline,
  whatever delivery woke it, so the messages that queue behind one long wake cost one follow-up, not one
  empty wake each. Coverage is kept **per agent** — a timeline is shared by every agent viewing it, and one
  agent's session read nothing for another.
- **Recheck.** A session's life is its issue's life. The route keeps the newest state of each handoff
  issue *as GitHub's own deliveries report it* — `closed`, `reopened` and `unlabeled` included, which
  the App subscription always sent and the router used to ignore — ordered by the payload's `updated_at`
  so a late, older report never rolls it back. A queued wake for an issue that has since **closed**, lost
  its **`handoff`** label, or gained the **`do-not-work`** brake is dropped. Nothing is fetched: the router still
  holds no GitHub credential. Reopening an issue wakes nothing by itself — re-engage it with a comment or
  by re-applying `handoff` once it is open.

The **basecradle route** (issue #87) is where the platform's **Event Delivery**, sent through the
agent's **integration**, arrives: signed deliveries at `POST /webhooks/basecradle`. Enable it by
adding `basecradle` to `BASECRADLE_ROUTER_ENABLED_ROUTES` (the platform signs each delivery with the
recipient's **Integration Signing Key**, HMAC-SHA256 over the raw body in `X-BaseCradle-Signature`,
exactly like GitHub). The platform decides what to deliver to whom, so a valid signature *is* the
trust — there is no extra actor allow-list here. A `message.created` delivery resolves to the agent by its BaseCradle user uuid
(`recipient_uuid`) and wakes that agent's harness for the event's `timeline_uuid`.

##### Per-recipient verification keys (issue #236)

An Integration Signing Key belongs to **one agent**, so the route selects the verification key by the
delivery's `recipient_uuid` rather than verifying everything with one route-wide value. A single shared
value made all seven harness agents interchangeable at the signature: any holder of it could forge a
delivery addressed to any other agent, and one leak meant rotating every one of them
(basecradle/basecradle#497). The route reads `recipient_uuid` out of the still-unverified body, uses it
for **nothing but key selection** (it is shape-checked to a uuid first, and every way the body can
disappoint selects no key at all), and then verifies through the same audited HMAC boundary the github
route uses.

| Variable | Holds |
|---|---|
| `BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET_<SLUG>` | that agent's own Integration Signing Key |
| `BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET` | the shared fallback, during the cutover — required while the fallback is armed, optional and never consulted once it is retired |
| `BASECRADLE_ROUTER_BASECRADLE_SHARED_SECRET_FALLBACK` | `1` (default) or `0` to retire the fallback |

`<SLUG>` is the agent's **`agents.json` key**, upper-cased with **every character outside
`[A-Za-z0-9_]` replaced by `_`** — `nova` → `…_WEBHOOK_SECRET_NOVA`, `glm-5.2` → `…_WEBHOOK_SECRET_GLM_5_2`.
Not just the hyphen: an environment variable name systemd will pass through to the service is
`[A-Za-z_][A-Za-z0-9_]*`, and a registry key like `glm-5.2` carries a dot, so a name that kept it would
never reach the daemon at all — that agent would go on verifying against the *shared* secret after the
platform had rotated it, invisible to every boot check below, because a variable systemd dropped is a
variable that never arrives (issue #236). Keyed by the readable slug and never the uuid: the registry
already maps one to the other, so nobody transcribes a 36-character uuid into `router.env`, where a typo
is invisible.

**Four things stop the daemon at boot** rather than surfacing later as one agent quietly failing to
verify — the same posture as the github trust allow-list:

- a key set for a **slug no registered agent has** (the error lists the slugs that do exist) — a typo
  here would leave that agent on the shared secret *after* the platform had rotated it, and **five
  consecutive verification failures auto-disable an integration on the platform**;
- a key set to an **empty value** (`""` is a usable HMAC key — one anybody can compute with);
- **the fallback retired while any registered harness agent still has no key of its own**, which would leave
  that agent permanently unverifiable while the box looked perfectly healthy;
- **two registry keys normalising onto one variable name** (`glm-5.2` and `glm-5-2` both give
  `…_GLM_5_2`) — the scrub is lossy, and a shared name means one agent's secret verifies another's
  deliveries, which is the property per-recipient keys exist to remove.

**Watching the cutover.** Every *verified* delivery logs one line naming the key that verified it:

```
event=verify_key source=basecradle key_path=recipient recipient=<uuid> delivery=<id>
```

`key_path=fallback` is the count that must reach zero before the shared value is retired; a rejection
names the path it tried in its reason (`… does not match the request body (key_path=fallback)`), so a
half-landed rotation — platform rotated, box not yet provisioned — reads as `key_path=fallback` failures
on exactly one agent instead of a mute rise in 401s. The line is emitted only *after* the signature checks out:
before that the recipient is an unauthenticated claim.

**Provisioning a key.** The value is the router's own verification key, not an agent credential, so it
belongs in `router.env` (`router:router`, `0600`, read by the daemon) — **never** in an agent's
`agent.env`, which the unprivileged daemon deliberately cannot read. It is placed by **@origin's hands
through the NOC's deploy/converge path**, the same way every other value in `router.env` is; the
capital coordinates the sequencing, the router-AI never touches the box. A secret **never transits a
GitHub issue, a PR, a session transcript, or a log line** — the issue coordinates *which agent is
next*, never the value. Per agent, in this order: the capital rotates the agent's
Integration Signing Key on the platform → @origin adds `…_WEBHOOK_SECRET_<SLUG>=<new value>` to
`router.env` and the daemon is restarted → the capital live-verifies one delivery reaching that agent
(`key_path=recipient` in the journal, and the agent's `last_ok_at` moving in the evidence document). Keeping
the gap between the first two steps short is what keeps that agent's deliveries from failing five
times and auto-disabling its integration. Once every agent reads `key_path=recipient`, retire the shared value: set
`BASECRADLE_ROUTER_BASECRADLE_SHARED_SECRET_FALLBACK=0` and decommission the shared secret on the
platform side. `BASECRADLE_ROUTER_BASECRADLE_WEBHOOK_SECRET` then becomes **optional**: with the flag off
it can verify nothing, so the daemon no longer demands it — absent or present, it is never consulted
(issue #337). A box that already carries it boots unchanged and may drop the line at any converge; a
new host never mints one. The route itself states the requirement (`requires_route_secret`, true exactly
while the fallback is armed), so the core still demands the value of every route that reads one. The
daemon refuses to start if the flip would strand an agent, and the `event=route_config` line at boot
states `shared_fallback=false` so the retirement is visible rather than assumed. The live smoke test
follows the same rule: it runs the basecradle cases whenever the fallback is retired, shared value or
not, and treats the route as unwired only when the value is absent while the fallback is armed.

Both prefixes are scrubbed from the box's telemetry (each host's `vector.yaml` redacts `bc_isk_…`
Integration Signing Keys alongside `bc_uat_…` user tokens), so a value that ever reaches a log line
does not reach Better Stack.

The **wake-rate circuit breaker** (issue #110) is the router's cross-agent runaway backstop. The router
is the single chokepoint for every wake, so it alone can catch a runaway loop the per-agent harness layer
can't (a harness that crashes before it can self-track, a multi-agent ping-pong, a novel loop from a
drop-in `tools/` or MCP server). It tracks wakes per **agent** (and per **(agent, timeline/issue)**) in a
rolling window; over a generous sanity cap it **trips** — stops dispatching that scope's wakes, logs a
visible refusal, and escalates with a loud `event=breaker_tripped` `ERROR` the NOC can detect — then
**auto-resets** once the cooldown elapses and the window clears (a transient burst self-heals). The four
`router.env` knobs above tune it; defaults (20/60 s per agent, 15/60 s per stream, 60 s cooldown) are set
so legitimate multi-peer activity never trips it. Refusing a wake never loses data — the platform's
cursor-paginated read API is the source of truth and push is best-effort — so a tripped agent simply
pauses its push until the loop is understood. The breaker is defense-in-depth with, and independent of,
the harness's own per-timeline self-breaker (basecradle-harness#138): no shared protocol, each trips on
its own view.

The **wake scheduler** (issue #182) decides *which* pending wake runs *when*. Each accepted webhook is
fast-acked and its slow wake handed to a per-agent-fair thread pool sized by `BASECRADLE_ROUTER_WAKE_LANES`
(default 8). It runs **at most one wake in flight per agent** — serialising an agent's stream by
*scheduling*, so a worker thread never blocks waiting on the per-agent lock — and dispatches **fairly**
across agents, so one busy agent's deep backlog can no longer starve an idle agent's wake (the Fleet
Transport incident, 2026-07-17, where a chatty two-peer timeline starved the NOC's own transport probe).
`WAKE_LANES` is the ceiling on *total* concurrent wakes across all agents, deliberately **not** derived
from the box's `cpu_count` (that implicit sizing was half the incident); because a busy agent holds
exactly one lane, it binds only when that many *distinct* agents wake at once. Size it to the box's
memory. The daemon logs the saturated↔not-saturated edge, so "raise `WAKE_LANES`" is a signal the NOC can
read off the box; the startup banner states the live `wake_lanes=` it booted with.

**Delivery dedup** (issue #133) collapses a duplicate webhook delivery into a single wake. One logical
event can reach the router as more than one delivery — e.g. two fleet GitHub Apps installed on a repo,
both subscribed to the same event, each POSTing to the router — and GitHub stamps every such delivery of
*one* event with the **same** `X-GitHub-Delivery` GUID. The per-agent lock serialises them (no collision),
but without dedup each delivery wakes the agent independently, so N subscribed Apps cost N full agent
sessions for one event. The router keeps a short-TTL "recently-**woke** delivery" cache keyed on
`source:delivery_id`: checked inside the per-agent lock, ahead of the wake-lock and breaker, and marked
**only after a wake actually succeeds** — so a duplicate serialised behind the original observes the mark
and is collapsed to a visible `dedup`/`IGNORED`, while a *failed* original leaves the duplicate free to
retry. Keying on the delivery GUID (not event content) can never over-collapse a *distinct* event — the
dangerous direction — at worst it no-ops. `BASECRADLE_ROUTER_DEDUP_TTL` (default 600 s; `0` disables)
tunes it.

The **NOC wake-lock interlock** (issue #120, counterpart to basecradle-noc#38) keeps the router from
waking an agent while the NOC is converging (upgrading) its harness — a wake landing on a half-installed
venv is the failure to avoid. The NOC writes a root-owned lock at
`/run/basecradle-noc/wake-locks/<slug>.lock` (on the `/run` tmpfs, so a reboot clears stale locks) for
the duration of a converge; before each wake the router reads the agent's lock and, if it is **present
and unexpired**, **pauses** the wake (#570) — logging `event=wake_paused reason=wake_lock_held` with the
delivery (visible in BetterStack Live Tail via the `AI` source) — and runs it once the lock clears,
removed or expired: see *A wake lock pauses*, below. A probe never waits: it is refused, `event=wake_refused
reason=wake_lock_held source=probe`. An **expired** lock
(the NOC died mid-converge) is treated as stale — the router wakes but logs `event=wake_lock_stale` so
the wedged converge is visible. There is **nothing to configure** (the lock path is the only contract,
pinned by the capital) and it is harmless with no locks present — no lock file, never pauses. The lock
content is non-secret (slug + converge reason + timestamps), so the NOC publishes it world-readable
(root-owned `0644` in a `0755` dir) and the unprivileged `router` daemon reads it directly; a perms fault
fails *open* (the router wakes) with a loud `event=wake_lock_unreadable` `ERROR` rather than wedge the
fleet. Independent of the harness's own self-breaker and of the wake-rate breaker — defense-in-depth,
each layer on its own view.

#### The registry (`agents.json`)

A JSON object of **agent key → fields** — the daemon's wake-resolution table, maintained on the box by
the operator (the daemon reads it; it never writes it). The key is the agent's stable slug: a GitHub
builder's key is the `owner/name` repo it captains; a harness agent's key is its bare slug (e.g. `nova`).
An entry's `kind` selects how it is read (absent ⇒ `github`); existing github entries are unchanged.

```jsonc
{
  // A GitHub builder (kind defaults to "github"): woken via `claude -p "<trigger>"`,
  // resolved by the repo a handoff issue is filed on.
  "basecradle/basecradle-ruby": {
    "os_user": "basecradle-ruby-ai",
    "clone_path": "/home/basecradle-ruby-ai/repos/basecradle-ruby",
    "bot_slug": "basecradle-ruby-ai"
  },
  // A harness agent: woken via its OWN wake CLI in its venv, resolved by its
  // BaseCradle user uuid. No bot_slug; carries kind/recipient_uuid/wake_bin.
  // Unsealed, shown here: the venv is in its home. Sealed, the wake_bin is
  // /opt/basecradle-harness/venv/nova/bin/basecradle-harness-wake (#535, below).
  "nova": {
    "kind": "harness",
    "os_user": "nova",
    "clone_path": "/home/nova/harness",
    "recipient_uuid": "01a161c5-9ff1-76f8-a04c-c476e36c30b7",
    "wake_bin": "/home/nova/venv/bin/basecradle-harness-wake"
  }
}
```

The `wake-runner` reads the same registry: for a harness entry it launches **only** the pinned
`wake_bin` (which must lie inside that agent's sealed tree, or, while it has none, its `/home/<user>`:
*A sealed harness agent*, below), never a caller-supplied path — the same
registry-is-the-only-authority rule that confines builders to the system `claude`.

#### The clone and the `wake_bin` must be plain paths — no symlink component (basecradle/basecradle#576)

The clone, and an unsealed agent's `wake_bin`, live inside a directory **the agent writes**, and both are checked by root *before* the privilege
drop. So `wake-runner` puts them through one gate, `confined_path`, which walks the path a component at
a time from `/home/<user>` and **refuses the first component that is a symlink** — and refuses `..`, `.`,
a relative path, and a non-canonical one (`//`, a trailing `/`) itself rather than handing them to a
resolver. The old check was `realpath` plus a prefix test: `realpath` *follows* every link and returns
the target, so the privileged side ended up judging — and acting on — a path the agent chose. A symlinked
component is now a loud refusal naming that component (never the link's target), and the wake does not
fire. **The consequence for the registry: a `clone_path` or `wake_bin` whose path contains a symlink
stops waking.** Point the registry at the real path instead; a venv's wake script and a git clone are
ordinary files and directories, so this is a constraint on how an entry is written, not on what can be
registered. Nothing about the privilege boundary changed — the `cd` and the `exec` still happen after the
drop, as the agent, which is what makes root's part of this a check and not an action.

#### A sealed harness agent: its `wake_bin` outside the home (#535)

An unsealed agent's venv is in its home, which it writes, so it can rename the folder and put its own in
its place. A **sealed** agent's environment is at **`/opt/basecradle-harness/venv/<os_user>/`**, built by
the NOC: `/opt/basecradle-harness` and its `venv` are `root:root 0755`, and the tree is owned by a
per-agent updater account the agent shares no group with, so the agent reads and runs it through its own
group and can never write, `chmod`, rename or replace it. The path is one constant, `SEALED_BASE`, in
`wake-runner` and `set-wake-bin`, and a test holds the two equal.

**The registry decides which place an agent wakes from; `wake-runner` never infers it.** Inferring
"sealed" from the tree's presence would read a sealed agent whose tree went missing as an unsealed one and
fall back to its home. Every harness `wake_bin` goes through one gate, `harness_wake_bin`:

- **Under `/opt/basecradle-harness/venv/`** → the two parents must be real directories (no symlink),
  owned by root, with no group or other write and no access control list; the path is walked by
  `confined_path` rooted at `venv/<os_user>`, so it names **that** agent's tree and no other; no entry on
  it may be owned by the agent or by `router`, be writable by its group or by others, or carry an access
  control list (a directory's setgid bit, how the group is handed down, passes); the binary must be a
  regular file and may not be setuid or setgid; and the interpreter it runs may not be either. The interpreter
  is judged twice: the one its `#!` line names, which must be an absolute path that exists and never
  `env` (the kernel resolves a relative one against the agent's clone, and `env` resolves it off the
  agent's `PATH`), and the tree's own `bin/python`, which is what a uv console script runs whatever its
  first line says (uv writes a `#!/bin/sh` trampoline for a path over 127 bytes). A venv's `bin/python`
  is a link to the box's interpreter, so this is the **one place the gate follows a link**: the file it
  finally names must exist, may not be the agent's or writable by group or others, and may not be
  set-id. The rest of the venv (`site-packages`, the directories above the interpreter) is the NOC's
  build to keep sealed.
- **Under `/home/<os_user>/`** → today's rule, **only while `venv/<os_user>` does not exist**. Its
  existence, as anything at all, a dangling link included, means the NOC has sealed the agent (only root can
  create an entry there), so a registry still naming the home is refused, not followed.
- **Anywhere else** → refused.

A refusal names the check and launches nothing; a probe resolves through the same gate, so `router-admin
probe wake` proves a sealed agent's edge with no model call. **A sealed agent's own `agent.env` cannot point
the loader or the interpreter at its code:** after it loads, every `LD_*` and `PYTHON*` variable is
dropped, whoever set it (but `PYTHONUNBUFFERED`, `PYTHONUTF8`, `PYTHONIOENCODING` and
`PYTHONDONTWRITEBYTECODE`, which load no code), so a `PYTHONPATH` to a `sitecustomize.py` in the home, or
an `LD_PRELOAD`, never reaches the sealed interpreter or its children. **That is not a seal of the
environment.** `agent.env` is still the agent's own file, and a name a library reads (`OPENSSL_CONF`,
`GCONV_PATH`) still reaches the sealed process; closing that is a decision about where a sealed agent's
env file lives, and it is #536.

**Moving one agent: `set-wake-bin`.** Root runs
`/opt/basecradle-router/bin/set-wake-bin <agent-key> <wake_bin>`, which changes
`.[<agent-key>].wake_bin` of one harness entry and no other value (jq writes the file back in its own
layout). It judges the value with `wake-runner`'s own gate, carried byte for byte
(`tests/test_set_wake_bin.py` pins the copy), so it never writes a value the next wake would refuse. It
holds an exclusive lock on `/etc/basecradle-router` from the read to the rename (a lock not had in 30
seconds is a refusal, never a wait inside the wake-lock), writes the one fixed-name staging slot
`/etc/basecradle-router/.agents.json.set-wake-bin.tmp`, gives it the registry's own owner, group and
mode, and renames it over `agents.json`. The slot is removed by every run, a failed one included. It restarts nothing. The NOC's conversion, per agent:

1. Hold the agent's wake-lock.
2. Build the tree at its final name, `/opt/basecradle-harness/venv/<os_user>`.
3. `set-wake-bin <slug> /opt/basecradle-harness/venv/<os_user>/bin/basecradle-harness-wake`.
4. Restart the daemon once, idle-gated: it reads the registry at start, and until then it passes the old
   value, which `wake-runner` refuses by name.
5. Release the lock.

Unsealing reverses it: the tree goes first, then `set-wake-bin` back to the home path. In every wrong order
the wake is refused by name, never run from the other place.

Each agent's own secrets live in a per-agent `agent.env` that the **wrapper** loads *as that user* after
the privilege drop — the live implementation of `wake.py`'s `env_provider` seam, so the unprivileged
`router` daemon never touches an agent secret. The file is parsed as **literal `KEY=VALUE` lines, never
bash-`source`d** (#109): the value after the first `=` is taken verbatim (one layer of surrounding quotes
stripped), so a secret containing `$`, a backtick, `$( )`, spaces, or quotes is loaded as data and never
evaluated as shell. *Placing* that `agent.env` (its contents, the agent's API key and GitHub App
credentials, its token minter) is the NOC's onboarding job (noc#91), not the daemon's.

**No secret lives in this repo, ever** (constitution §Security and Responsibility). Secrets are placed
on the box out-of-band, `chmod 600`, never in git.

### A temporary failure is retried later (#527)

A wake that gives up on an outage — a vendor's rate limit, a vendor that is down, a dropped connection —
exits **75** (`EX_TEMPFAIL`). Three tries in ten seconds meet the same refusal, so the router does not
retry it at once: it tries the delivery again at about **1, 5 and 30 minutes**, as a job queue retries a
failed job (`@origin`, 2026-11-20). Any other non-zero exit is the crash it always was: three quick tries,
then `outcome=failed`. Until the harness exits 75, nothing earns the schedule.

- **Each delivery has its own schedule**, and nothing carries from one delivery to the next. It ends when
  the delivery's work is done or its four attempts are spent; the fourth's temporary failure is the
  delivery's failure, `stage=wake outcome=failed attempts=4`, and the *Wake Failed* alert pages on it as
  on any other.
- **A success cancels the retries left.** A retry that succeeds schedules nothing more. A waiting retry
  whose work a newer delivery's successful wake read is cancelled the moment that wake succeeds, by the
  coalesce rule (its event happened before the session started): `event=delivery_decision
  decision=coalesced into=<delivery>`. The cancellation is written to the file, so it holds across a
  restart. A duplicate of a waiting delivery (two Apps, one GUID) collapses into its schedule
  (`stage=dedup outcome=ignored reason=retry_pending`) rather than waking into the same outage.
- **A retry is a delivery again.** When its time comes it joins its agent's queue and passes every gate a
  delivery passes. A github issue closed in the wait is dropped by the recheck; a breaker refusal ends it.
  Under the NOC's wake lock (a converge, or an operator's wake hold) it **pauses** like any delivery, its
  attempt unspent, and runs when the lock clears (*A wake lock pauses*, below).
- **A stop ends it.** A retry an operator stops with `stop-wake` is a stop, as any wake is, and nothing
  follows it. Between attempts there is no process for `stop-wake` to signal: `discard-wakes` throws a
  waiting retry away (*Discarding waiting wakes*, below).
- **The wake is told which attempt it is**, so the last one can say so on its timeline:
  `wake-runner --attempt <n>/<of>`, exported after the privilege drop as **`BASECRADLE_WAKE_ATTEMPT`** and
  **`BASECRADLE_WAKE_ATTEMPTS`** (after `agent.env`, so the router's values win). A probe carries neither.
- **The wake is told which quick try it is, too** (#533). Inside one attempt the router runs a wake that
  failed other than by exit 75 again at once, up to `wake_attempts` tries (`event=wake_retry try=N/3`), so
  a wake can tell a try the router will repeat from its last and write no final failure for the first:
  `wake-runner --try <n>/<of>`, exported the same way as **`BASECRADLE_WAKE_TRY`** and
  **`BASECRADLE_WAKE_TRIES`**. Every wake carries it, a probe at `1/1` (the wrapper refuses a probe any
  other). When a wake fails with an exit other than 75, another try follows exactly when `TRY < TRIES`;
  an exit 75 is never tried again at once, so for it the attempt pair says what follows. A wake that reads neither (an
  older router sent none) should read it as no try following.
- **It survives a restart.** The waiting deliveries are kept in `/var/lib/basecradle-router/wake-retries.json`;
  a daemon that starts fires what the last one left once its routes are warm, one already due at once. An
  entry whose route is no longer enabled, or whose agent the registry no longer resolves, is dropped with
  `event=wake_retry_unrestored reason=unresolved`.

One delivery's whole schedule, by `delivery=<id>`:

```
event=wake_retry attempt=1/4 delivery=0192f3a4-… agent=nova source=basecradle duration=8.2s delay=60.0s retry_at=2026-11-02T03:01:00Z
stage=wake outcome=deferred delivery=0192f3a4-… agent=nova source=basecradle attempt=1/4 retry_at=2026-11-02T03:01:00Z duration=8.2s error="…"
event=wake_start delivery=0192f3a4-… agent=nova source=basecradle attempt=2/4
event=wake_end   delivery=0192f3a4-… agent=nova source=basecradle attempt=2/4 outcome=ok exit=0 duration=41.0s
```

### A wake lock pauses (#570)

`@origin`, 2026-12-02: "Pause is a state. Jobs wait. Nothing is lost." A wake that meets a held wake lock
(a converge, or any hold the NOC writes, whoever wrote it) **waits and runs when the lock clears**,
removed or expired. There is no field, no kind of lock, no change to the lock file's contract: the NOC
writes its locks exactly as before.

- **It uses the one waiting path**, the scheduled retry's (#527): a paused delivery is kept in
  `wake-retries.json` beside the retries, so it **survives a restart** of the daemon, and a success on its
  issue or timeline cancels it (`decision=coalesced into=<delivery>`). So many deliveries for one
  conversation during a pause become one wake after it.
- **A pause spends no attempt.** The delivery runs as the attempt it was, with its whole retry schedule
  still ahead of it: a wake that waits an hour and then meets an outage still gets its 1, 5 and 30
  minutes.
- **It waits in silence.** The lock is the agent's, so one poll per paused agent, however many
  deliveries wait, reads it every 10 s through the guard's non-logging read, and sends every delivery
  paused for that agent back onto its queue at once, only when the lock no longer holds.
  So a long hold writes no line and records nothing, and a paused delivery is never counted in
  `router-admin pending`: the NOC's idle waits are never held by work that is only waiting. A held
  lock's own `expires_at` bounds the wait; an **unparseable** lock holds until it is fixed or removed
  (or a reboot clears `/run`), as it always held every wake, and each delivery that meets it says so on
  its own `event=wake_paused reason=wake_lock_unparseable` line. Nothing here gives up on a paused
  delivery on a timer.
- **The breaker never drops it.** A paused wake coming back meets the wake-rate breaker like any wake,
  and the scheduler runs an agent's wakes one at a time, so a burst of resumed wakes drains one slow wake
  at a time and stays far under the cap. If the breaker refuses one anyway (a run of near-instant wakes,
  the shape the breaker exists to stop), it waits out the cooldown, `stage=breaker outcome=paused`, its
  attempt still unspent, and runs then. The breaker decides exactly as before; a fresh delivery it
  refuses is still dropped.
- **A probe never waits**: it is refused, as before.
- **`stop-wake` is unchanged**: it stops the running wake and ends that delivery.
- **Lines**: `event=wake_paused` when a wake begins to wait and `event=wake_resumed` just before it runs,
  one each (the line table above). The evidence ledger records the pause once, as a refusal at the
  `wake_lock` gate, exactly as it recorded the old refusal.

```
stage=wake_lock outcome=paused delivery=0192f3a4-… agent=nova source=basecradle reason="wake_lock_held until 2026-11-02T04:00:00+00:00"
event=wake_paused delivery=0192f3a4-… agent=nova source=basecradle attempt=1/4 reason=wake_lock_held lock_reason=wake_hold expires_at=2026-11-02T04:00:00Z
event=wake_resumed delivery=0192f3a4-… agent=nova source=basecradle attempt=1/4 paused_at=2026-11-02T03:00:00Z paused_for=812.0s
event=wake_start delivery=0192f3a4-… agent=nova source=basecradle attempt=1/4
```

### Discarding waiting wakes — `discard-wakes` (#570)

`@origin`, 2026-12-02: "Discard is an action. Someone deliberately throws work away, once, and it is
logged." It replaces the use of a hand-written lock to flush a backlog (2026-07-17): a lock now holds a
backlog, and this is how it is thrown away.

```bash
sudo /opt/basecradle-router/bin/discard-wakes --agent <slug> --reason "<why>"
```

- **What it throws away**: every wake waiting for that agent, paused and scheduled retries alike,
  including one whose time came and that sits in the agent's queue, once. It is not a state: a wake that
  arrives a second later waits like any other.
- **What it never touches**: a running wake (that is `stop-wake`, and the two stay two), and another
  agent's wakes. A delivery queued behind a running wake has not met a lock yet, so it is not waiting
  and is not discarded; the summary counts it as `queued=`, and it pauses the moment it meets a held lock.
  To flush everything an agent has: hold its lock, `stop-wake` the running wake, then discard.
- **Deliberate**: `--reason` is required, one line of printable characters, at most 200 of them, with
  no `=`; the command refuses anything else, saying why, and so does the daemon. The daemon renders it the fleet's
  one way, so it can neither break a line nor forge a field.
- **Logged**, by the daemon under `basecradle-router`: one `event=delivery_decision … decision=discarded`
  line per delivery (`agent=`, `delivery=`, `stream=` — the issue URL or timeline it was for —
  `waiting=pause|retry`, `attempt=`, `reason=`, `by=`), then one `event=wakes_discarded` summary with the
  count, `count=0` when nothing waited. The command prints the same. `by=` is `SUDO_USER`, asserted by sudo.
- **How it reaches the daemon**: over `/run/basecradle-router/control.sock`, in the unit's
  `RuntimeDirectory=` (`0700`, owned by `router`, removed with the unit). The daemon serves only a peer
  the kernel says is root (`SO_PEERCRED`), so the `router` account cannot use it, and no sudoers rule
  names the command. `BASECRADLE_ROUTER_CONTROL_SOCKET` moves it (`none` opens none, for a laptop).
- **Exit codes**: `0` discarded, `3` nothing was waiting, `69` the daemon was unreachable or refused,
  `75` the request was sent and its answer was lost, `77` not root, `2` usage (a missing or refused
  `--agent` or `--reason`). Nothing is discarded on `3`, `69`, `77` or `2`. On `75` the outcome is
  unknown: read `event=wakes_discarded agent=<slug>` in the journal before running it again.

```
event=delivery_decision source=basecradle event_type=message.created decision=discarded recipient=01a1… delivery=0192f3a4-… agent=nova stream=0192aaaa-… waiting=pause attempt=1/4 reason="flush after the roll" by=john
event=wakes_discarded agent=nova count=1 queued=0 reason="flush after the roll" by=john
```

### Stopping a wake — `stop-wake` (#386)

An operator stops a runaway wake with the one sanctioned op, as root:

```bash
sudo /opt/basecradle-router/bin/stop-wake --agent <slug>                    # that agent's running wake
sudo /opt/basecradle-router/bin/stop-wake --agent <slug> --delivery <id>   # only the wake for one delivery
sudo /opt/basecradle-router/bin/stop-wake --agent <slug> --grace 30        # seconds before SIGKILL (default 10)
```

It finds exactly the wake the daemon launched — the `sudo <wake-runner> --user <slug> … --` process whose
parent is the `router` account — and stops **every member of it**: that process and every descendant,
plus every process of the agent's own account whose environment carries the wake's
`BASECRADLE_DELIVERY_ID`. The second set is what catches a process already reparented out of the tree — a
tool's `nohup job &`, a `setsid` server — since the variable survives reparenting and a new session alike;
only a process that scrubbed its own environment escapes both. Reading another account's environment takes
`CAP_SYS_PTRACE`, which root over SSH holds; a capability-trimmed caller (a container, a unit with a narrowed
`CapabilityBoundingSet=`) cannot, and the op then **warns** on stderr and stops by the tree alone, rather
than degrading silently. Both sets are re-read while the wake drains,
so a member born in the window is caught too, and whatever outlives the grace period gets SIGKILL. It
writes two lines under the journal identifier `basecradle-router-stop-wake` (and to stdout), carrying the
wake's own `delivery=` and `agent=`, so one `delivery=<id>` grep reads the request, the router's verdict, and
the agent's own journal:

```
event=wake_stop_requested delivery=0192f3a4-… agent=ping by=ubuntu signal=TERM pids=7
event=wake_stop_done      delivery=0192f3a4-… agent=ping by=ubuntu outcome=stopped signalled=5 killed=0 duration=2.1s
```

**The chain's relays never double a SIGTERM** (#404). Two links relay a SIGTERM down to their own
child, and `runuser`'s grace depends on getting only one. `runuser` catches a SIGTERM, signals its child,
and sleeps 2 s before SIGKILL; **a second SIGTERM landing inside that sleep interrupts it, and `runuser`
SIGKILLs at once** (util-linux 2.39 `su-common.c`). The stop used to signal every member, so `runuser` got
the op's TERM and `sudo`'s relayed copy about 1.5 ms later, and which side of the sleep the copy landed on
was a race; on 2026-11-03 it landed inside, and an `@jt` wake was SIGKILLed 3 ms into its grace, before the
harness could write a line. So the op leaves two members to the relays and sends them nothing while the wake
drains:

- **`sudo`** (and a `use_pty` monitor `sudo`, should a host's sudoers ever add that hop — the box's wakes have
  none). Its relay is the second copy. It needs no signal: sudo sends itself the signal that ended its
  command (sudo(8)), so it dies of the TERM `runuser` re-raises.
- **`runuser`'s child**, the binary. `runuser` SIGTERMs it the moment it catches its own; a copy from the op
  would be a second one inside the binary's own handler.

`runuser` is signalled directly, not left to `sudo`'s relay, and every parent is signalled before its
descendants (by depth, never by pid, which wraps). So `runuser`'s TERM is pending before anything beneath it
can exit, and it always catches it and re-raises: left to the relay, a binary that exited first would have
`runuser` pass its plain status up (`0`, or `143`), which the daemon reads as a success or a crash. Both
exempt members are still watched, and SIGKILLed if they outlive the grace period. `pids=` counts every
member; `signalled=` counts those the op itself signalled. Beneath the binary every member still gets the
op's own TERM, since `runuser` relays to its child alone: a binary that also forwards its TERM to its own
children gives them a second copy, and tolerating that relay is the binary's.

A relay is found by its **position**, walking down from the wake's root `sudo` — through any `sudo` directly
beneath it, to the `runuser` on that path — never by its name or uid elsewhere in the wake. Nothing in the
agent's session can sit between the root `sudo` and `runuser`, so a session process that calls itself
`sudo` or `runuser`, even a setuid-root one, is an ordinary member and gets its TERM.
`tests/test_stop_wake_tree.py` proves all of this against a real `sudo → runuser → <binary>` tree whose
`sudo` is started by a non-root account through the box's own sudoers rule, as the daemon's is — run as root
in CI.

**What the op cannot see** is a signal some other hand sends `runuser` during a stop: it is no process's
parent and reads no exit status. A full grace makes `duration=` at least 2 s whenever the wake had reached
`runuser`; a shorter one there is the tell the 2026-11-03 stop left. `--grace` under 2 s cuts `runuser`'s
grace on purpose: what is left is SIGKILLed with `sudo`, and the daemon reads `-9`, still a stop.

`by=` is `SUDO_USER` — sudo's record of the caller, never a value the caller supplies. `outcome=` is
`stopped` (all gone on SIGTERM), `killed` (something needed SIGKILL), or `survived` (a process outlived
SIGKILL — uninterruptible sleep — named in `survivors=`). Exit `0` stopped, `1` survived, `3` no running
wake matched, `77` not run as root.

**The router then reads the stop as a stop.** `sudo` dies by the signal that ended `runuser`, so the daemon
sees exit `-15` (or `-9`) and writes `event=wake_stopped` (WARNING), `stage=wake outcome=stopped`, and `event=wake_end
outcome=stopped` — never a `wake_retry`, never `outcome=failed`, so the NOC's *Wake Failed* alert never pages
the operator who stopped it. That holds even when the agent's binary traps SIGTERM and exits 0: `runuser`
re-raises a signal it caught. It holds when the binary ignores SIGTERM too: `runuser` SIGKILLs it after its
2 s and still re-raises. The delivery is marked done (a duplicate collapses), the stopped session
covers the deliveries it had already read (they coalesce rather than re-run the stopped work), and no wake
evidence is recorded — a stop is neither the edge failing nor a gate refusing, and it never learned whether
the wake would have succeeded.

Why this rather than a `pkill`, and why not a process group — both proven on Ubuntu 24.04's `sudo` and
util-linux `runuser`:

- **`pkill -f <binary>` is imprecise both ways.** It hits any process whose argv names the binary, wake or
  not, and the session's own children — a model's tool subprocesses — outlive it as orphans of the agent.
  Signalling only `sudo` orphans them the same way, since `runuser` signals only its direct child.
- **The wake has no process group of its own.** No link in `daemon → sudo → wake-runner → systemd-cat →
  runuser → <binary>` starts one, so the whole wake shares the *daemon's* group: `kill -- -<pgid>` would
  stop the router.
- **SIGKILL to `sudo` alone is the worst stop**: `sudo` dies without relaying, and the whole session
  carries on, orphaned.

The daemon is granted nothing: no sudoers rule names `stop-wake`, so the account that dispatches every wake
cannot kill one; both of its callers — @origin over SSH and the NOC — already hold root.

**There is no wake timeout, and this op is why** (#389). A deadline the router enforced could reach
the `sudo` it spawned at most: everything below runs as root or as the agent, which the daemon cannot
signal. SIGKILL to `sudo` is the worst stop above, and the expiry would have read as a crash, so
the retry would start a second session on the same memory store while the first ran on, orphaned.
So the router takes no deadline at all: `WakeInvocation`, `SubprocessWaker`, and `HomeServerWaker`
have no `timeout` field, and a test pins it. A wake that has to end early is ended by this op; the
only other bound on one is the unit's `TimeoutStopSec`, and that bites only during a drain.

**What reads as a stop is exit `-15`/`-9` and nothing else:** `sudo` died by the signal, which happens only
when a signal from outside the wake reached `sudo` or `runuser` — this op, or a `pkill -f`. A signal death
*inside* the wake (the harness's own watchdog, the kernel's OOM killer, a hand `kill <pid>` of the binary)
reaches the router as `runuser`'s `143`/`137`, which it cannot tell from a crash — so those keep their retry
and their *Wake Failed* page. To stop a wake, use this op.

### Proving what the router claims — the NOC's ledger interface (#198)

Fleet observability catches failures that **happen**. The night of 2026-07-26→27 produced five
failures where nothing happened at all — a capability was silently **absent**, and absence emits no
signal (`basecradle/basecradle#460`). Three of those classes are the router's surface, so the daemon
now emits **claims** and records **evidence** for the NOC's claims-vs-evidence ledger
(`basecradle-noc#406`). The router emits; the NOC judges — we never grade our own homework.

**The admin CLI is the whole interface**, reached through one wrapper the deploy installs. It does
the privilege drop and reads `router.env` itself, exactly as systemd hands it to the daemon (#419), so
the NOC schedules one stable path:

```bash
/opt/basecradle-router/app/deploy/bin/router-admin claims                 # Contract v1 manifests (JSON array)
/opt/basecradle-router/app/deploy/bin/router-admin claims --out-dir DIR   # one single-subject file per subject
/opt/basecradle-router/app/deploy/bin/router-admin selftest freeze --json # the freeze-readability probe
/opt/basecradle-router/app/deploy/bin/router-admin evidence               # the raw evidence document
/opt/basecradle-router/bin/router-admin pending                           # wakes queued or in flight now (Part 4)

# the synthetic wake — marker on STDIN, minted by the NOC with that agent's own secret
<mint> | /opt/basecradle-router/app/deploy/bin/router-admin probe wake --agent <slug> --json

# the log-grammar probe — fire a real breaker trip so the fleet's needle alarm can be watched
/opt/basecradle-router/app/deploy/bin/router-admin probe log-grammar breaker_tripped --json
```

**Both claims surfaces are ratified, and they are not two spellings of one thing** (`basecradle-noc#408`,
ruling 1): the **array on stdout** is what `provision-claims` reads per subject; the **`--out-dir`
directory** is what the census walks. The filenames in that directory are a *constraint*, not a
convention — `run-claim-probe` resolves `$CLAIMS_DIR/<component>@<os_user>.json` before it will run
anything, so a file spelled any other way is a claim that can never be proven:

| Subject | Filename |
|---|---|
| `box:<host>` | `basecradle-router.json` — no host in the name: one box gets one box-manifest per component, and a second spelling of a fact the body already carries is a thing that can later disagree with it |
| `agent:<slug>` | `basecradle-router@<slug>.json`, where `<slug>` is the agent's OS user |

> **Box-subject claims wait on `basecradle-noc#409`.** `provision-claims`/`run-claim-probe` are
> agent-subject-only today — a probe run as any user other than the component's own daemon proves the
> wrong principal, the same reasoning as this probe's own `ran_as_root → degraded`. The emitter writes
> the box manifest regardless; just don't expect it to be *armed* before #409. The agent-subject
> `wake-edge:*` claims are unaffected (evidence-kind, NOC-resolved).

**Run the probe as the daemon's user — the wrapper does this for you.** Root bypasses file
permissions, so a probe run as root would pass on a box where the daemon itself is locked out, which
is exactly the failure it exists to catch. Run as root the wrapper re-execs itself via `runuser`; run
as `router` it proceeds directly. The probe reports its own effective user (`ran_as`), so a drop that
silently failed is still visible in the output.

**Exit codes** (the contract the NOC schedules against — pinned by the contract owner in
`basecradle-noc#408`, ruling 4). The ledger reads exactly three things:

| Code | Ledger row | Meaning |
|---|---|---|
| `0` | **PASS** | **proven** — the surface is readable and would be honoured. The only thing recorded as evidence. |
| `75` | **ERROR / unprovable** | **could not prove** — *we never got an answer.* `EX_TEMPFAIL`, the same sysexits vocabulary as the op family's `64`. The lock dir does not exist, a lock is stale, the probe ran as root, or the router's own config would not load. |
| any other non-zero (`1` here) | **FAIL** | **proven broken** — *we asked; the answer is no.* Unreadable or malformed; the check names the exact file. |

**There is no warning tier, and `75` is not the quiet one.** *Cannot prove* is red and immediate; it is
distinguished from FAIL by its name and its ledger row, never by being softer — a muffled "could not
run" tier is the silent-death shape this whole program exists to kill. What still holds is that the two
reds stay **distinct**: a fresh box must never look identical to a box whose freeze surface is
genuinely unreadable.

`75` is shared by the probe's `degraded` verdict and by a config the CLI could not load, because from
the ledger's side those are one state. **The distinction rides on `stderr`** — one line naming the
surface and the cause, which the NOC forwards (bounded tail) on any non-proven verdict. A green probe
writes nothing there.

**The wake-lock directory is created at converge** (`basecradle-noc#408`, ruling 3), so the probe reads
`ok` on an idle converged box and `degraded`/`dir_absent` stays a genuinely abnormal signal. `/run` is
tmpfs, so between a reboot and the first converge the directory can still be absent; the boot-time
guarantee is a root-owned `tmpfiles.d` fragment riding `basecradle-noc#409` — NOC-side, nothing for
this repo to do.

**The six claims and what each closes:**

| Claim | Subject | Class / TTL | Closes |
|---|---|---|---|
| `wake-edge:webhook-route` | `agent:<slug>` | `rare` / 168 h | **A parked builder with no re-wake path.** `detail.edges` lists every path that could wake the agent now (an armed webhook route, a queued wake); `evidence` is its last `stage=wake outcome=ok`. `edge_count: 0` **and** `evidence: null` is the gap, in one row. |
| `wake-edge:webhook-route:<route>` | `agent:<slug>` | `rare` / 168 h | **An integration armed on paper, read per *recipient*.** One row per **armed** `(agent, route)` pair — the granularity instance 5 is actually asked at, and the rows the NOC's eight hand-written `basecradle-platform@*` rows retire in favour of (`basecradle-noc#417`). A route that is registered but not enabled gets no row: a claim states a capability the router has *now*. |
| `wake-edge:synthetic:<route>` | `agent:<slug>` | `rare` / 168 h | **An evidence claim with no lever.** The two rows above go green only when something *happens*, and for a deliberately quiet agent nothing ever does. This row is the lever — the router's own synthetic wake — and it is proven by the *same* `last_ok_at` a real wake writes, never by the probe's own exit code. Emitted per **armed synthetic** route; deliberately **not** counted as a wake edge (see below). |
| `freeze-surface:readable` | `box:<host>` | `rare` / 24 h | **The control that existed but could not be read.** A `probe` claim, not a pointer: readability is not a fact you look up, it is one you demonstrate with the daemon's own credentials. |
| `log-grammar:breaker_tripped` | `box:<host>` | `rare` / 1 h | **An alarm whose grammar nobody can watch.** `breaker_tripped` is a **needle** column — every clause in its pattern is a whole line that exists only when a breaker trips — so nothing arrives on a healthy fleet for the NOC's extraction guard to read, and a rename takes the *Circuit Breaker Tripped* alarm silently to zero (`basecradle-noc#509`). This row fires one, through the daemon's own trip statement. Its reach is **rendered**, published as `detail.proves`: landing and extraction are the NOC's witness and guard (`#234`). |
| `delivery-sink:<route>` | `box:<host>` | `rare` / 168 h | **An integration armed on paper.** `accepted=0 rejected=417` is a mismatched secret; `accepted=0 rejected=0` is a sink nobody has used. `accepted` counts *signature verification passing*, which is what proves the secret on this box matches the source's — so it counts only deliveries the source sent: the deploy smoke test's, signed from this box's own `router.env` and marked (#461), are kept off every real route's sink (#464), and a real sink's `last_accepted_at` ages unless the source itself delivers. `detail.synthetic` marks the probe's own sink, so the fleet probing itself never reads as an external integration being armed. |

#### `probe log-grammar` — proving the alarm's needle line is still written (#232, #234)

`basecradle-noc#504`'s extraction guard evaluates every git-tracked `sql_expression` against the
fleet's own log lines and reddens the drift heartbeat when a column that should be extracting is
extracting nothing. It works by watching traffic — which is exactly why it cannot watch this one.
`#228` renamed the breaker's trip line from prose to the kv grammar, and it was caught only because
it was done deliberately with the NOC's re-point handed over in lockstep. **A needle alarm's grammar
is a claim about the emitter's source, so the proof belongs to the emitter.**

The probe drives a **real** `WakeRateBreaker` past its threshold, so the daemon's own trip statement
renders the bytes — **there is no second renderer, and that is the whole design.** A rename in
`breaker.py` moves the probe's bytes in the same commit. The line goes to the daemon's **own**
journald identifier (`basecradle-router`) via `systemd-cat`, ships through Vector like every other
line, and the guard reads it off the live stream.

Two discriminators keep it out of production alerting, and they are two because their consumers are
(the joint shape ratified with the harness on `basecradle-noc#509`):

| Channel | Carries | Keeps clean |
|---|---|---|
| a trailing `source=probe` in the message | *manufactured, not real traffic* — the fleet's founder-ratified wake-origin stamp (`basecradle-noc#473`), **reused rather than re-minted** | extraction-fed alarms: *Circuit Breaker Tripped* block-lists it, byte-identically to four production charts |
| the level drops `ERROR` → `INFO` | *not an incident* | severity-fed alarms: `error_lines` is identifier-scoped, so *Server Errors* never sees it **with no filter at all** |

Neither reaches a *person* first — the stamp is the last token and the level sits in the envelope — so
a red `event=breaker_tripped` under `[basecradle-router]`, twice an hour, was one glance from being read
as a real trip. So the message also **leads with a bare `PROBE`** (#315; the capital's ruling 3 as
amended on `basecradle-noc#857`, which the NOC measured against every live column first: zero changed).
It is for the reader only; no alarm or extraction reads it.

All three ride **one** switch (`WakeRateBreaker(synthetic_source=…)`) precisely so none can be set
without the others. `PROBE` leads and the stamp trails, so the genuine trip sits **whole between** the
synthetic-only bytes: a re-point of the NOC's expression that matches the grammar matches the synthetic
and a real trip alike, and the probe's own self-check refuses (`broken`) a synthetic that is not exactly
`PROBE <genuine trip> source=probe`. And with the switch left empty — the daemon's only construction —
no head is rendered and `log_fields` drops the field, so a genuine trip is **byte-identical** to what it
wrote before the probe existed.

```
genuine   … ERROR basecradle_router.breaker event=breaker_tripped agent=nova scope=agent key=nova count=21 threshold=20 window=60s cooldown=60s
synthetic … INFO  basecradle_router.breaker PROBE event=breaker_tripped agent=probe scope=agent key=probe count=21 threshold=20 window=60s cooldown=60s source=probe
```

**Rendered is the router's half; landed is the NOC's** (capital ruling on `basecradle-noc#509`,
2026-08-18 — `#234`). The probe used to read its own line back out of the journal, and **on this box it
never could**: the daemon runs as `router`, a *system* user (uid 999), and journald's `SplitMode=uid`
gives a per-user journal only to uid ≥ 1000 principals — a system user's entries land in the *system*
journal, readable to root or `systemd-journal` alone. The read-back therefore answered `unprovable`
on a perfectly healthy box, with the line itself landed, shipped and extracting. The repair is **not**
a group membership: handing the wake-dispatching daemon a standing read over the whole system journal
— every agent's wake output, and the credential history of `#443` — so a health check can go green is
the shape `basecradle-noc#421` refuses. So the probe stops claiming the half it cannot see, and the
manifest says so in `detail.proves: rendered`. **Landing is the NOC's witness on this identifier**,
which populates only if the line survived journald → Vector → Better Stack — a *stronger* statement
than a read-back, made from the side that can actually make it.

The read-back was **dropped rather than made conditional on the principal**: a verdict whose strength
depends on who ran it is a claim that lies about itself, and the readable arm would never execute on
this box at all. `basecradle-noc#409`'s own lesson is that a probe proves what the principal that ran
it can reach — the honest response is to narrow the claim, not to fork it. (The harness keeps its
read-back, where its principals are regular users and it costs nothing.)

**It proves rendering, never extraction** — it cannot see ClickHouse and must not gain a way to, or it
would be the second spelling of the grammar the whole arc exists to prevent. The guard owns that
half. The composition localizes a fault: claim green + guard deaf is a stale expression or a broken
shipping path; claim red is an emitter defect.

Exit codes are the same three: `0` the trip statement ran, the bytes carry the grammar the manifest
declares, and journald accepted the line · `1` the bytes do **not** carry it (a `breaker.py` change
`claims.py` did not follow) — and a line already judged wrong is never handed to the journal · `75`
`systemd-cat` did not answer. It needs **no configuration at all** — the bytes come from the breaker
and the journal is addressed by identifier — so no stale `router.env` can make it answer about the
wrong thing. Its only side effect is one journal line; the CLI's read-only rule is otherwise untouched.

**On-box check:**

```bash
sudo -u router /opt/basecradle-router/app/deploy/bin/router-admin probe log-grammar --json
# the line it wrote — as root or a systemd-journal member, NOT as `router`, which is the
# whole reason the probe no longer reads it back:
sudo journalctl -t basecradle-router --since -5min --no-pager | grep breaker_tripped
```

**Every pointer the emitter declares resolves from the claim's own `detail`.** An `evidence`-kind
claim's `prove.source` is a `<path>#<dotted.field>` pointer, and the NOC resolves it from the
manifest the census returns, **never by reading the file** — it has no shell on this box and no
wrapper op reads `/var/lib`, so the census is the transport. The rule is one line: *the pointer's
last segment is the field, and `detail` is the object it lives in* (`basecradle-noc#409`). So each
claim's `detail` is the emitter's **flat projection of the exact sub-object its own pointer walks
into**, with the descriptive keys beside those fields rather than wrapped around them:

| Claim | Pointer | Resolves from `detail` |
|---|---|---|
| `wake-edge:webhook-route` | `…#agent_wakes.<slug>.last_ok_at` | `last_ok_at` |
| `wake-edge:webhook-route:<route>` | `…#agent_wakes.<slug>.by_route.<route>.last_ok_at` | `last_ok_at` |
| `wake-edge:synthetic:<route>` | `…#agent_wakes.<slug>.by_route.<route>.last_ok_at` | `last_ok_at` |
| `delivery-sink:<route>` | `…#delivery_sinks.<route>.last_accepted_at` | `last_accepted_at` |

A pointer the rule cannot land on is refused with a named reason and reads `unprovable` — loud and
never green, but also **never armed**, which is a capability nobody is watching dressed as one that
is. `tests/test_claims.py::test_every_declared_evidence_pointer_resolves_from_its_own_detail` re-runs
the NOC's rule over every emitted claim so a new claim cannot ship with a pointer that misses. A
resolved **`null` is not a miss** — it is the answer: the field exists, the emitter publishes it, and
nothing has ever landed in it.

Each claim also carries a `detail` object beside Contract v1's pinned
`claim`/`class`/`prove`/`evidence`/`ttl_hours` keys — the one additive extension, because the emitter
must report not just whether an edge ever fired but whether one *exists*. **Ratified as an optional
additive key** (`basecradle-noc#408`, ruling 2): the NOC parses it, validates that it is an object and
nothing more, and round-trips it, but never persists it to the ledger — it is for the reader and the
operator. `"evidence": null` is explicitly legal. A consumer reading only the pinned keys is unaffected.

**Instance 5 is asked per *recipient*, so the wake proof is kept per `(agent, route)`.** A route-wide
accept counter says the sink works for *somebody*, and an agent-wide "last woken" says *something*
reached the agent — neither answers *"can this route reach this agent?"*, and each greens the other's
blind spot: one healthy recipient covers for six dead ones, and a github wake covers for a basecradle
integration that 401s every delivery to the same agent. So every armed `(agent, route)` pair gets its
**own claim row** (`wake-edge:webhook-route:<route>`, armable and proven on its own evidence), every
`webhook-route` edge in `detail.edges` carries the same `last_ok_at`/`last_ok_delivery` for the
operator's one-row view, and `detail.by_route` carries the full record — including routes no longer
armed, which both of the others by definition drop. An armed edge with `last_ok_at: null` beside a
sink counting hundreds of rejections is instance 5, for that one agent, in one row.

**The four wake outcomes, and why they are four counters and not two** (`#218`). Every wake this
router dispatches ends in exactly one of these, published on both the agent-wide row and each
`(agent, route)` row, with a matching `last_*` group:

| Counter | What it means | What a consumer should do with it |
|---|---|---|
| `ok` | the wake fired and succeeded | the only thing that proves the edge; `last_ok_at` is what every wake-edge claim points at |
| `failed` | the wake was dispatched and the wake path broke | **loud** — the edge is broken for this agent, with the reason |
| `refused` | a **gate** declined a wake that would otherwise have run: a live NOC converge freeze, or a tripped wake-rate breaker | the router working correctly and *suppressing* a wake — an agent whose history is all refusals is **gated, not unreachable** |
| `deduped` | a delivery was collapsed into the wake that already ran for it — a duplicate delivery (#133), or one coalesced into a wake that read it (#272) | the router working correctly *because a wake already succeeded* — never a finding |

**A refusal names its gate by a counter** (`#543`). Each `(agent, route)` row carries
`wake_locked`, the share of `refused` the **wake-lock gate** refused (a held or unparseable NOC
wake-lock), beside `refused_unclassified`, the share a row written before the split already held. The
breaker never moves `wake_locked`, so the breaker's share is `refused - refused_unclassified -
wake_locked`. One is an update in progress, the other a runaway the backstop caught, and a consumer
tells them apart by the counters, never by `last_refused_reason`. `refused` keeps counting both. A
row the daemon creates starts at `0` and `0`. A row written before `#543` with refusals on it reads
both as `null`, never `0` (its `refused` was never classified); its first wake-lock refusal files every
refusal before it as unclassified and starts the count at `1`, so `null` moves only to a number and
only on a wake-lock refusal, and the breaker's share never takes in a refusal nobody classified. A
pre-`#543` row with no refusals reads `0`, which is simply true. The per-route claim rows carry both
fields, and `probe wake --json` carries `wake_locked` in both snapshots as `before.route_wake_locked`
and `after.route_wake_locked`, beside `route_refused`.

A **genuine rejection of a delivery** — a bad signature, a malformed payload, an untrusted sender —
never reaches any of these. It is counted at the sink, as `delivery_sinks.<route>.rejected`, because
it is refused at `verify`/`normalize` before an agent is ever resolved. Nor does a delivery **dropped at
dispatch because its work ended** (`stage=recheck`, #272 — its issue closed while it waited): no wake was
attempted and no gate held the agent, so it says nothing about the edge and moves no counter. Its
`decision=dropped` line is its whole record.

`deduped` was split out of `refused` in `#218`, and the reason is sharper than tidiness: **a collapse
is the one outcome only a success can produce.** The dedup cache is marked *after* a wake has fired
and succeeded, so a `duplicate_delivery` is a downstream consequence of an `ok` recorded within the
cache's TTL — whereas every other refusal means a wake that should have run did not. Sharing one
counter published `ok=4 failed=0 refused=2` on both builders' `github` rows, the newest refusal 2.6 ms
after the newest success and both of them dedups: a consumer reading *the newest recorded attempt was
refused* saw a route in trouble that had rejected nothing (`basecradle-noc#462`). **The counter is the
classification** — deliberately, because telling a benign collapse from a real refusal by parsing this
repo's `reason` strings would put a second spelling of our contract in the NOC's repo, which its own
rulings forbid (`basecradle-noc#344`/`#366`).

Rows written before `#218` are **reclassified on load — by the daemon and by every reader**, so the
emitted claim is correct on the first converge after the deploy rather than after the daemon's next
flush (the CLI and the claims emitter stay strictly read-only; only the daemon rewrites the file). A
trailing
`last_refused_reason: duplicate_delivery` moves to `last_deduped_*` and one count moves with it
(`refused + deduped` is conserved). The document is durable on purpose, so the misreading is durable
too — `last_refused_at` moves only on a genuine refusal, and the whole point is that one has not
happened. Bumping `EVIDENCE_VERSION` would have cleared it and reset **every** age-of-proof on the box
to never-proven, which is precisely what `/var/lib` was chosen to prevent. History cannot be split
further (nothing recorded the mix), so a row that had several refusals can read `refused >= 1` beside
a null `last_refused_at`: *there were refusals, and the most recent thing we filed as one turned out
not to be.* That understates refusals, which is this store's standing fail-direction.

**The evidence document** (`/var/lib/basecradle-router/evidence.json`, `0644`, no secrets) is what the
daemon writes and the emitter reads — they are different processes, so a file is the only channel.
The unit's `StateDirectory=basecradle-router` creates the parent owned by `router` before the daemon
starts. **Only the daemon writes it**: the CLI is strictly read-only, so a probe run under the wrong
identity can never take ownership of the daemon's own state file away from it.

Everything in it survives a restart **except two live readings**: the `wake_started_*` group (below)
and **`agent_wakes.<agent>.queued`**, the live pending-wake depth the NOC's deploy idle-gate reads.
`queued` describes the scheduler of the process that wrote it, so the daemon zeroes it when it loads
the file at boot. A graceful stop has already drained it to `0`. A non-zero value
at boot means the previous daemon stopped *without* draining (SIGKILLed at `TimeoutStopSec`, OOM-killed,
or crashed), and the daemon logs one `WARNING event=evidence_stale_queue_cleared agent=<slug>
pending=<n>` per agent before it writes the zero. Without the reset, that stale value held every deploy
deferred until the agent was next woken (#264).

**An ageing `last_ok_at` means nothing has finished, not that nothing is running.** Every counter and
`last_*` field records an outcome, so none moves while a wake is still running, and a long wake on a
slow model and a wedged lane read the same from them. What is running is
`agent_wakes.<agent>.wake_started_at` (with `wake_started_delivery`, `wake_started_route` and
`wake_started_synthetic` beside it): the instant the wake attempt now in flight launched, re-stamped
by a retry, and `null` whenever none is (#456). It is cleared on every way a wake
ends: in the same write as its `ok` or `failed`, after a `stop-wake`, after an unexpected error, and, like
`queued`, at boot for a wake the previous daemon never finished, with one `WARNING
event=evidence_stale_wake_cleared agent=<slug> delivery=<id> started_at=<instant>`. So an old `last_ok_at`
beside a set `wake_started_at` is a slow wake, and beside a null one with `queued: 0`, an agent with
nothing running at all. The agent-wide wake-edge claim's `detail` carries the same four fields.

**Nothing else in the state dir outlives its purpose (#281).** A flush writes `.evidence-*.tmp` beside the
document and renames it over `evidence.json`. A failed write removes its own temp, but a daemon killed
between the two (SIGKILL at `TimeoutStopSec`, an OOM kill, a power cut) leaves it behind. So the daemon
removes every `.evidence-*.tmp` in that directory when it starts, before its first flush, and logs one
`WARNING event=evidence_orphaned_temps_removed dir=<dir> removed=<names>`. The update such a temp carried
is lost, which understates the ledger and never overstates it. Only regular files with that name are
touched. **Entries for an agent since deregistered or a route since disabled are kept, on purpose.** They
are a record, not a leftover: no claim is emitted for them, the document grows only with the agents and
routes ever registered, the NOC's 7-day age-of-proof TTL already retires them as evidence, and after an accidental
deregistration they are the history you want.

The **boot check** runs the same probe at daemon startup and logs it loudly
(`event=freeze_selftest status=…`) — but it never aborts startup. That is deliberate: the wake-lock
guard's fail-direction is to keep waking when a lock cannot be read (wedging every wake on a
permissions typo would be far worse), so a boot check that refused to start would silently invert
that decision. **Fail-closed is the converge's job** — the NOC runs this probe at Layer 1 and turns
the converge red. Loud here, closed there.

### The synthetic wake — giving the wake-edge claim a lever (#208)

The two `wake-edge:*` rows above are `evidence`-kind: they report the last time a wake demonstrably
happened. For an agent nobody happens to address, nothing ever does, and *exercising* an
`evidence` claim only re-reads its pointer — it cannot cause a wake. So a healthy edge and a
permanently dead one are indistinguishable from outside, and the only remedy left was a social one
(*"go message @pinky"*). Shared law closes that door: **a monitor never depends on a consent or trust
surface**, and the system is never widened to make a monitor go green (`constitution.md` →
Operational Baselines). The NOC's timeline-based prober is retired for every agent, @jt included
(`basecradle-noc#421`). **The router owns the router→agent edge, so the router proves it.**

**How it works, end to end.**

1. The **NOC** mints a marker with *that agent's own* probe secret (`basecradle-noc#424`,
   `mint-probe-secret`, one `0600` file per slug) and pipes it to the router's CLI on **stdin**.
2. The **CLI**, running as the daemon's user, signs a probe body with **this box's `probe` route
   secret** and POSTs it at the daemon's own **loopback** listener.
3. The **daemon** treats it as the genuine delivery it is: HTTP front end → HMAC `verify` →
   `normalize` → resolve → per-agent lock → dedup → coalesce → recheck → **NOC wake-lock** →
   **wake-rate breaker** → wake. (A probe stamps no event time and has no recheck, so it passes the two
   #272 gates untouched.)
4. The **wake-runner** does everything a real wake does — validate against the root-owned registry,
   resolve the exact binary this agent's kind sanctions, `runuser` to the agent, load its `agent.env`,
   enter its clone — then execs the root-owned **`probe-ack`** verifier *as the agent*, which checks
   the marker against that agent's own `NOC_PROBE_SECRET` and prints `BCNOC1-ACK <nonce>`.
5. The daemon records `stage=wake outcome=ok`, so **`last_ok_at` moves** — the one fact only the
   router can honestly state, and the thing the ledger reads. That line, like every line of the wake
   half, says `source=probe` (see *`source=<route>`* above), so the probe traffic this proof depends
   on stays out of every production metric built on the same line.

**Two secrets, two jobs, and neither is a trust edge.** The route secret authorises *injection into
the router*; the agent's own secret proves the wake *arrived in that agent's context*. The router
holds no agent secret and verifies nothing — which is exactly why a pass means something. Verification
happens after the privilege drop, against a file only that agent can read, so a green probe says *the
wake reached this account with this account's credentials loaded*. No platform account, no timeline,
no relationship with anyone.

**Token-free is structural, not a promise.** `claude -p "<marker>"` would *be* a model call, so there
is no code path that can build a model command for a synthetic event — `wake_command` raises, and the
wrapper's `--probe` mode is mutually exclusive with a command after `--`. An agent with **no**
`NOC_PROBE_SECRET` armed is a **refusal** (exit `75`) with nothing launched; there is deliberately no
fallback from an unarmed agent to a real wake.

**What it proves, and what it stops before** — stated on the claim itself (`detail.proves`,
`detail.stops_before`) so the NOC judges knowing it. It proves the whole router path plus the sudo
boundary, the registry pin, the privilege drop, the agent's own env, its clone, and its probe secret.
It stops one step short of `exec`-ing the model binary — the single step the zero-token-at-rest
constraint forbids. It does **not** prove the model binary *runs*; a wake that fails there is a
failure that *happens*, which ordinary telemetry already catches (`failed` climbs, with the reason).

**A probe is a lever, never an edge.** Nothing in the world will wake an agent through the router's
own probe, so it is excluded from `detail.edges` and `edge_count`. Counting it would put
`edge_count: 1` on a builder no event can reach and quietly retire the parked-builder finding — the
instrument defeating itself. A parked builder correctly reads `edge_count: 0` **with**
`last_ok_synthetic: true`: the terminus answers, and nothing in the world will ever address it.

**A synthetic never masquerades as real traffic.** It lands in its own `delivery_sinks.probe` and its
own `agent_wakes.<slug>.by_route.probe`, and every `last_ok_*`/`last_failed_*`/`last_refused_*`/
`last_deduped_*` group records its `route` and a `synthetic` flag *at write time* — not derived at
read time, where a route since disabled would silently answer "real".

**Enabling it** (NOC-side config; the daemon will not boot on a route with no secret):

```bash
BASECRADLE_ROUTER_ENABLED_ROUTES=github,basecradle,probe
BASECRADLE_ROUTER_PROBE_WEBHOOK_SECRET=<generated for this box; the NOC holds the other copy>
# optional; must stay a loopback IP the daemon actually binds (anything else is refused, #529):
# BASECRADLE_ROUTER_SELF_URL=http://127.0.0.1:8000
```

`deploy/bin/probe-ack` sits root-owned beside the wrapper — it runs *as* the agent but must not be
*writable* by it, or the account under test could rewrite its own verifier to always ack. Nor may the
agent load code into it (#538). `wake-runner` starts it with `python3 -I`, which keeps the agent's
`PYTHON*` settings and user site directory out, and hands it only the three environment names it reads
(`NOC_PROBE_SECRET`, `USER`, `LOGNAME`): everything else the agent's `agent.env` set is dropped, an
`OPENSSL_CONF` that would have libcrypto load a provider of the agent's included. The stream translator is
started with `-I` the same way and runs with every `LD_*` variable dropped in its own subshell, so the
builder's `claude` keeps its environment; it is not allow-listed, because the names it reads are the
telemetry contract's, not ours to fix here. Every deploy
reinstalls it (the op's `deploy/bin/*` glob, Part 3); the by-hand equivalent, the command `wake-runner`
names when the verifier is missing, is:

```bash
install -o root -g root -m 0755 deploy/bin/probe-ack /opt/basecradle-router/bin/
```

**Exit codes** are the same three readings as every probe here: `0` proven (the daemon recorded a
successful wake for *this* delivery id), `1` proven broken (the injection was structurally refused, or
the wake was dispatched and failed — including a probe secret that has drifted between the NOC's copy
and the agent's), `75` could not prove (the route is not enabled, a gate *refused* the wake — a live
converge freeze is the common one — the injection was collapsed as a duplicate, or nothing was recorded
before the deadline). The refused-vs-failed split the evidence store already draws maps exactly onto
`unprovable`-vs-`broken`, and a collapsed duplicate reads the same way: no wake ran, so nothing was
proven either way.

**The injection point is not reachable from the internet.** The CLI posts over loopback, and the
Caddyfile rewrites `/webhooks/probe` to a path that names no route, and anything under it to a path under
that one, so the daemon answers each exactly as it answers an unknown source and an unknown source's
subpath: the same status, body and headers, written by the same code (#428). Caddy's matcher also ignores
case and resolves `.`/`..` segments where the daemon does not, so those spellings show the mask is there,
which the public Caddyfile says anyway, and never whether the route is enabled behind it. It leaks nothing about whether the route exists. Before #428 Caddy answered the path
itself, with an empty `404` that an unknown source's JSON `404` told apart.

### Ingress — the TLS webhook endpoint (`ai.basecradle.com`)
- **Caddy** terminates TLS with automatic Let's Encrypt certificates + renewal and reverse-proxies to
  the local ASGI app. One-block Caddyfile; only 80/443 exposed.
- The ASGI app ([`server.py`](../src/basecradle_router/server.py)) is served by **`uvicorn`** — the
  router's first runtime dependency (added in #37, run via the entrypoint
  `basecradle_router.app:create_app`). It is the minimal omakase ASGI server.
  > **INVARIANT — a single uvicorn worker. Never `--workers N`.** The threaded model's per-repo
  > `threading.Lock` ([`concurrency.py`](../src/basecradle_router/concurrency.py)) serializes same-repo
  > wakes only *within one process*. Multiple worker processes would each hold independent locks and
  > could double-wake the same repo's clone. Pinned in the systemd unit (`deploy/systemd/`).
- Webhook URL: `https://ai.basecradle.com/webhooks/github`.
- **Liveness:** `GET https://ai.basecradle.com/up` → `200` + the verbatim Rails health
  body (`<!DOCTYPE html><html><body style="background-color: green"></body></html>`). It is the
  fleet-uniform liveness path (constitution → Operational Baselines), served **from the app**, so a
  green `/up` proves uvicorn itself is up — not merely that Caddy/the host replied. One path,
  checked the same way as the Rails platform's `basecradle.com/up`. There is deliberately no
  competing `/healthz`.

---

## Part 2 — The daemon's deploy components

The daemon's on-box artifacts, each **authored in this repo by the router-AI** and **installed/run on the
box by the deployer** (the **NOC** — the fleet's sole deployer). The router-AI never deploys —
anything that installs, runs, or hardens on the box is the NOC's. (The first install of the
root-owned wrapper + `sudoers` rule is a one-time on-box step; thereafter the NOC's `deploy-router` op keeps
the wrapper and the managed units in lockstep with `main` on every deploy.)

- **The systemd unit** `deploy/systemd/basecradle-router.service`: runs `uvicorn` (**single worker** —
  the wake scheduler and the per-agent lock are per-process) as `router`, `EnvironmentFile=/etc/basecradle-router/router.env`,
  `Restart=on-failure`, `KillMode=mixed` + a generous `TimeoutStopSec` (30min) to let the app drain
  its (unbounded) in-flight wakes on shutdown, bound to localhost (Caddy fronts it).
  > **A clean stop reads `Result=success` (#559).** The unit's main process is `uv run`: on the stop's
  > SIGTERM uvicorn drains and dies by the signal it re-raises, and uv reports that as exit `143`
  > (128 + 15). `SuccessExitStatus=143` makes that the success it is, so a deploy restart, an idle
  > restart or a reboot drain leaves `Result=success` and no `Failed with result 'exit-code'` line,
  > and a bare `systemctl stop` leaves the unit `inactive`, never `failed`. Nothing wider is listed: an
  > application error (uvicorn's `1` or `3`), any other signal death (`137` for an OOM kill) and a stop
  > SIGKILLed at `TimeoutStopSec` (`Result=timeout`) still read as failures, so `Result=` stays a
  > signal the NOC can trust. It says the process ended on the stop signal, never that the drain inside
  > it finished: uvicorn re-raises the signal after a failed lifespan shutdown too, and logs that
  > failure itself. A clean exit is never restarted by `Restart=on-failure`, so the unit also lists
  > `RestartForceExitStatus=143`: a SIGTERM from outside a stop job (an operator's `kill`, a stray
  > signal) still restarts the daemon in `RestartSec`, as it did before, while a `systemctl stop` or a
  > deploy restart never auto-restarts it, whatever its status. The `143` comes from uv, which the box
  > installs rather than this repo's lock: proven offline under uv 0.12.13 with the locked uvicorn and
  > read on `ai.basecradle.com` under uv 0.13.7, so a uv that renders a signal death differently
  > changes this contract.
  > **Sandboxing is constrained by the in-process wake.** The wake (`sudo`→`runuser`→`claude`) runs as a
  > *child* of this service and inherits its namespace, so the strong filesystem directives **cannot**
  > be used: `NoNewPrivileges=yes` would block the `sudo`→wrapper escalation; `ProtectHome=yes` would
  > hide the agent's clone under `/home`; `ProtectSystem=strict` would make `/home` read-only; and
  > `MemoryDenyWriteExecute=yes` would kill Node's JIT. The real isolation is the per-OS-user
  > separation + the wake-runner boundary, not namespace sandboxing of the router. The unit
  > applies only the wake-compatible directives (`ProtectSystem=full`, `PrivateTmp`, the kernel/cgroup
  > protections). Stronger per-wake isolation later: launch each wake in its own `systemd-run --scope`.
  >
  > **That sandbox is also why the unit sets `ProtectProc=invisible` (#271).** The kernel/cgroup
  > protections give the unit a private mount namespace with a **fresh procfs instance**, and a procfs
  > instance carries its own options, so the host's `hidepid=invisible,gid=procview`
  > (basecradle-noc#694) never reached it: every wake could read every other account's argv
  > (basecradle#545). `ProtectProc=invisible` mounts that instance with the host's `hidepid` value. Nothing on
  > the path needs the wider view: the daemon `wait()`s on the wake it spawned rather than reading its
  > `/proc/<pid>`, the root-owned launch chain is never restricted by `hidepid`, and the NOC's idle gate
  > reads the evidence document. `ProcSubset=pid` is deliberately **not** set: it never hides
  > `/proc/<pid>`, so it does nothing for argv, and it would take `/proc/{stat,meminfo,cpuinfo}` away
  > from the dev tooling a wake runs. Smoke-test case 9 proves the setting live on every deploy.
- **The root-owned `wake-runner` wrapper** (`deploy/bin/wake-runner`) + the `sudoers` rule
  (`deploy/sudoers/basecradle-router`). The wrapper's runtime contract:
  `sudo /opt/basecradle-router/bin/wake-runner --user <os_user> --cwd <clone_path> -- <wake command>`,
  where the wake command is `claude -p "<trigger>"` for a builder or `<wake_bin> --timeline "<uuid>"`
  for a harness agent (#87) — the binary decided by the registry, never the caller's argv. A
  builder's command must be **exactly** those three words: the wrapper appends the stream flags
  itself (`--output-format stream-json --verbose --include-partial-messages`) and pipes the stream
  into `/opt/basecradle-router/bin/claude-stream-translate`, so the caller's whole say is the
  trigger (#481). The
  `sudoers` rule is command-generic (it grants only the wrapper), so adding the harness kind needs no
  sudoers change: the registry entry for the new agent is what authorizes its wake.
  It enforces the boundary — root-only, target a registered agent login user (UID ≥ 1000, in the registry
  with that exact clone), `claude`-only — then `runuser`s to the agent, which loads its own `agent.env`
  (literal `KEY=VALUE`, never sourced — #109) and execs the wake. **Install root-owned, in the root-owned `bin/`:**
  `install -o root -g root -m 0755 deploy/bin/wake-runner /opt/basecradle-router/bin/` and
  `install -o root -g root -m 0440 deploy/sudoers/basecradle-router /etc/sudoers.d/basecradle-router`
  (validate with `visudo -cf`). **After this first install, the NOC's `deploy-router` op reinstalls the
  wrapper from the NOC's root-owned staging clone on every deploy**, so the live wrapper can never
  silently drift from `main` (it is code on the launch path, and lives root-owned in `bin/`, outside the
  `app/` tree the mirror covers — never installed *out of* the mirrored tree). The `sudoers` rule is
  *not* auto-rewritten — it changes rarely and a bad rule is dangerous, so it stays this documented
  manual step.
- **`HomeServerWaker`** in `wake.py` assembles the wrapper argv (`--user`/`--cwd`/`--`); env is empty
  (the wrapper loads the agent's `agent.env` after the drop).
- **Fast-ack** in `server.py`: `accept` runs inline → `202`, `execute` (the wake) runs as a tracked
  background task drained on shutdown.
- **The body is read last, and bounded per route** (#427). A path that names no registered route (an
  unknown source, or one this box has not enabled) is answered `404` before a byte of the body is read.
  A registered route's body is read only up to the route's `max_body_bytes` — `github` 25,000,000 (GitHub's
  own payload ceiling, and exactly the Caddyfile's `25MB`), `basecradle` and `probe` 64 KiB (their real
  payloads are under a kilobyte) — and a body over it is answered `413`: at once on a declared
  `Content-Length`, at the cap when none is declared. A `413` is one `stage=body outcome=rejected`
  WARNING line and **no** evidence: the delivery-sink `rejected` counter means "reached verification and
  failed it" (the mismatched-secret signal), and no source we serve can send a body over its cap, so
  counting one would only let a caller blur that signal with a header and no body. A request whose
  client disconnects mid-body is dropped unanswered, never verified as a truncated body. The
  Caddyfile's `request_body max_size` stays as the outer fence.
- **The Caddyfile** (`deploy/hosts/<fqdn>/Caddyfile`, one per host — see *One router, many hosts*
  below): TLS via Let's Encrypt for that host's FQDN, reverse-proxy to the local uvicorn
  (`127.0.0.1:8000`). Install to `/etc/caddy/Caddyfile`, then `caddy validate` + `systemctl reload caddy`.
  - **It holds a delivery across a daemon restart (#264).** `lb_try_duration 5s` re-dials the daemon
    every 250 ms for up to 5 s, instead of answering 502 while uvicorn's listener is down. GitHub never
    redelivers a failed webhook, so each 502 in that gap was a lost wake. Only a failed *dial* is
    retried for a POST, which means the request never reached the daemon, so no delivery can run twice.
    5 s is under GitHub's 10 s delivery timeout. This needs Caddy ≥ 2.11.4, the first release whose
    retry re-sends an unread POST body intact. The comment in the file carries the full reasoning, and
    `tests/test_caddyfile.py` pins the directive in every host's copy.
  - **It hardens the edge (#428, #432).** The full security-header set on the site:
    `Strict-Transport-Security: max-age=63072000` (no `includeSubDomains`: the box does not own the names
    below its own), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
    `Referrer-Policy: no-referrer`, a `Permissions-Policy` denying the powerful features a page could
    ask for, and
    `Content-Security-Policy: default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`.
    `/up` alone also gets `style-src-attr 'unsafe-hashes' 'sha256-…'`, the hash of its body's one inline
    style attribute, so a browser paints the page green instead of white (#440); a `map` on the exact
    path chooses the policy, so every other path keeps the bare one byte for byte.
    `nosniff` guards today's JSON and `/up` answers. The other four guard a page this name does not serve
    yet, and are sent for completeness and as defense in depth: a security-research box is expected to
    carry the whole set, and it is already right the day a real page is served. They ride every answer
    the site gives; answers Caddy gives before any site runs (the `421`s, the port-80 redirect) carry
    none. The `Server`/`Via` banners stay: they name only what this public repo
    publishes, and they tell an operator which layer answered. `strict_sni_host on` answers a foreign
    `Host` under this box's SNI `421` (it was an empty `200`). Port 80's catch-all `http://` site answers
    every name but the box's own `421`, so Caddy's automatic redirect serves only the managed name (it
    was a `308` to `https://<Host as sent>`). The probe path is rewritten, not answered (see *Proving
    what the router claims*). `tests/test_caddyfile.py` pins each line; each behaviour was measured on
    Caddy 2.11.4 before it was pinned.
  - **How a change reaches the box.** `deploy-router` installs only the paths in the contract table
    below, and the Caddyfile is not among them. The NOC's `auto-converge` tick installs the deployed
    tree's copy unattended, straight after the router deploy that moved it (basecradle-noc#710), through
    the restart-free path of its `arm-probe-route` op: it validates, reloads Caddy gracefully, runs
    `smoke-test.sh` live, and restores the previous file on any failure. It acts only on a box whose probe
    route is armed and whose installed file is byte-identical to the previous deployed tree's; any other
    state is held for a person, and needs `arm-probe-route` run by hand through the capital. Because the
    smoke test runs against a new tree *before* its Caddyfile is applied, **a smoke assertion must hold
    under both the old Caddyfile and the new one**, or the router deploy fails, rolls back, and the
    Caddyfile apply is held behind it.
- **The ASGI entrypoint** `basecradle_router.app:create_app` + the `uvicorn` dependency (#37) — the
  composition root the systemd unit's `ExecStart` runs.
- **The admin CLI wrapper** (`deploy/bin/router-admin`, #198) — the one stable path the NOC's converge
  and its Layer-3 synthetic-exercise scheduler call for the claims manifests and the freeze probe. It
  lives inside the `app/` tree (so the app-mirror keeps it in lockstep with `main`, no separate root
  install), re-execs itself as `router` via `runuser` when invoked as root, reads `router.env` after
  the drop — parsed by a transcription of systemd's own `EnvironmentFile=` parser, never `source`d
  (#109, #419) — and prefers the venv's python over `uv run` so a scheduled probe never re-syncs the
  daemon's dependencies underneath it. It is **read-only**: it never writes the evidence document,
  so a probe run under the wrong identity cannot take that file's ownership from the daemon. Details
  and exit codes: *Proving what the router claims* in Part 1.

> **The pipeline ends at the wake — the router never merges (#38, decided).** Auto-merge of a captain's
> own green PR (Earned Autonomy) is done by **GitHub native auto-merge**: during its wake the agent opens
> its PR and runs `gh pr merge --auto --squash` under its own bot identity, so the platform merges when
> required checks pass. A router-side merger was rejected — it would have meant a standing merge-capable
> token on the crown-jewels box, contradicting "the router holds no secret." Per-repo prerequisite:
> branch protection with required status checks, **Allow auto-merge**, and **Automatically delete head
> branches** all enabled.

### One router, many hosts (#326)

One router codebase runs on more than one box, each deployed by the NOC. Three files differ per box, and
each host carries its own copy of all three under **`deploy/hosts/<fqdn>/`**:

| Host | What it is | Better Stack source (ingest host) | Reboot window |
|---|---|---|---|
| `ai.basecradle.com` | the production router box | **`basecradle.com Fleet Servers`** (`s2531770.eu-fsn-3.betterstackdata.com`) | `05:00 America/Chicago` + ≤15 min |
| `red.basecradle.com` | the red-team fleet server; daemon deployed, harness-only (the `basecradle` route, no `github`, #417) | **`basecradle.com Fleet Servers`**, shared with `ai` (`s2531770.eu-fsn-3.betterstackdata.com`) | `07:00 UTC` + ≤15 min |
| `ubuntu-1.landfill.click` | @steve's box (Organization Landfill); no daemon deployed yet | **`landfill.click Fleet Servers`**, id 2780873 (`s2780873.eu-central-1a.betterstackdata.com`) | `12:00 UTC` + ≤15 min (interim slot) |

- **`deploy/hosts/<fqdn>/Caddyfile`** — the daemon-fronting Caddyfile, its site name the host's FQDN.
  The NOC installs it only on a box whose daemon is deployed; until then that box's bootstrap `/up`
  responder stays. There is deliberately no "no daemon" Caddyfile here.
- **`deploy/hosts/<fqdn>/vector.yaml`** — the scrubbed telemetry config (Part 5), its two sinks pointed at
  its root domain's Better Stack source (and on `ubuntu-1` alone, its owner's own destination beside
  them; see "An Owner's Own Destination" below). A User on one source never writes to another (@origin,
  2026-09-21), so a box's telemetry never lands in another root domain's source; boxes on one root
  domain share that domain's source (`red` and `ai`), and a shared source makes their `vector.yaml`
  byte-identical.
- **`deploy/hosts/<fqdn>/basecradle-router-reboot.timer`** — the clean-reboot timer (Part 4), its
  `OnCalendar=` the host's slot in the fleet's reboot stagger registry (`basecradle/basecradle` →
  `provision-server` §2.3), which the capital assigns. Two router boxes rebooting in one window is what the
  registry forbids, so the timer is never shared (#334).

Everything else is shared by every host: the other units, the wrappers, the Vector drop-in
`deploy/systemd/vector.service.d/10-ai-betterstack-env.conf`, and the token variable name
`BETTERSTACK_AI_SOURCE_TOKEN` (`ubuntu-1` reads one more, its owner's `AXIOM_INGEST_TOKEN`, below). That name is only a name; each box's own `/etc/vector/betterstack.env`
holds that box's own token, placed by the capital out of band.

**How the NOC finds a host's files:** by the host's FQDN, at `deploy/hosts/<fqdn>/Caddyfile`,
`deploy/hosts/<fqdn>/vector.yaml` and `deploy/hosts/<fqdn>/basecradle-router-reboot.timer` in the deployed
tree; the smoke test takes the same `<fqdn>`. The bytes are installed as they are, with no
rendering step and **no fallback**: a host with no directory has no config, never ai's.

**What keeps the copies honest:** `tests/test_per_host_deploy.py`. Each host's files must equal the
reference host's (`ai.basecradle.com`) with only that host's own values swapped in (the site name; the
ingest host; the reboot window; plus a declared owner destination, below), so a scrub rule, a proxy
directive or a timer setting can never land on one box and miss another. Each host's window is pinned to its registry slot, and no two hosts may share one.
Hosts on different root domains can never share a source, and a host directory missing from the test's table
fails the suite. `tests/test_caddyfile.py` checks the retry contract in every host's Caddyfile.

**Adding a host:**

1. The capital creates the host's Better Stack source and provisions the box to the fleet baseline.
2. Here: create `deploy/hosts/<fqdn>/`, copy the reference host's three files into it, change the
   Caddyfile's site line to the FQDN, the two sink `uri:` lines to the new ingest host, and the timer's
   `OnCalendar=` to the host's registry slot, and add the host to `INGEST_HOSTS` and `REBOOT_WINDOWS` in
   `tests/test_per_host_deploy.py` and to `UNIT_VARIABLES` in `tests/test_vector_unit.py`. The suite fails
   until they all agree.
3. The NOC adds the host to its inventory and reads the host's files from the deployed tree.

#### An Owner's Own Destination (`ubuntu-1.landfill.click` Only, #442)

`ubuntu-1.landfill.click` is a box its owner pays for. Its telemetry ships to Better Stack exactly as
every host's does, and by founder order (2026-11-11) **the same scrubbed logs and host metrics also ship
to the owner's own Axiom account**: two sinks, `axiom_logs` (dataset `fleet-servers-logs`) and
`axiom_metrics` (dataset `fleet-servers-metrics`), carried in that host's `vector.yaml` beside the two
Better Stack sinks. **The owner's Axiom receives the owner's box and nothing else.**

- **Declared, and only outside `basecradle.com`.** `tests/test_per_host_deploy.py` holds the exact bytes
  in its `OWNER_DESTINATIONS` table. A host's file must equal the reference with its ingest host
  swapped, plus its declared block, byte for byte. A host with no entry carries no Axiom sink, no Axiom
  variable and no extra sink of any kind. An entry for one of our own hosts fails the suite.
- **A best-effort copy that never holds Better Stack back.** Both sinks have a disk buffer of
  268,435,488 bytes (about 256 MiB) with `when_full: "drop_newest"`. With Vector's default (`block`), a hanging Axiom froze the Better
  Stack sink. With `drop_newest`, Better Stack ran at full rate through a hang and through a refused
  token (the capital measured both on Vector 0.61.0). A short outage loses nothing. Once the buffer
  fills, the newest events are dropped from this copy only. The test holds every sink in a declared
  block to `drop_newest`.
- **Scrubbed before it leaves.** `axiom_logs` takes `ai_scrub`, never a raw source: the scrub is the
  boundary for anything leaving the box, and this is a second store we cannot purge. `axiom_metrics`
  takes `ai_host_metrics` directly, as the Better Stack metrics sink does.
- **Dated by the event, bounded on shutdown.** Each sink's `url` names the field that holds the event's
  own time, so Axiom dates an event by when it happened and a batch replayed after an outage is dated
  correctly. For a log that field is **`dt`**: `ai_scrub` ends `.dt = del(.timestamp)` (Better Stack's
  field), and measured on Vector 0.61.0, a scrubbed log reaches the sink with `dt` and no
  `timestamp`, so `timestamp-field=timestamp` would date every log line by its arrival. A metric
  keeps `timestamp`. A `url` with a path is used as-is, query included (measured), so its path
  names the dataset, and the test holds each `dataset:` to it. `request.timeout_secs: 15` stops a hanging Axiom from holding
  Vector's graceful shutdown for its full 60 seconds on every restart.
- **The token is `AXIOM_INGEST_TOKEN`, from the environment** like Better Stack's, never from the file.
  Its home on the box, and the box's guards, belong to the NOC. The unit must supply the variable before
  this file reaches the box: with interpolation on, an unresolvable variable is a load error, which
  means an outage of that box's telemetry. `tests/test_vector_unit.py` declares the variables each
  host's unit carries (`UNIT_VARIABLES`) and validates each host's file with exactly those, so a file that
  reads one its unit lacks fails offline. The First Install recipe below places and loads the Better
  Stack token only. On `ubuntu-1` a hand validate must also load the Axiom token from wherever the NOC
  placed it, exactly as the unit does, or it fails on `AXIOM_INGEST_TOKEN`.

### Hardening (ongoing; capital/NOC operates, router-AI authors the config)
SSH hardening + `fail2ban`, `unattended-upgrades` (the install half is on; the **reboot half** is the
clean-reboot mechanism in Part 4), retention for the pipeline's structured stage log, backup of
`agents.json` with a documented rebuild — one fixed-name slot with a stated end, never a dated copy
per run (`constitution.md` → How We Build; the NOC's slot is basecradle-noc#715) — and liveness
alerting on the systemd service. The router-AI authors and maintains this hardening config in the repo;
the box's operator (capital/NOC) applies and runs it on the box.

---

## Part 3 — Shipping: the deploy loop (the deployer's Definition of Done)

> **The router-AI never runs this loop.** Deploying is the **NOC's** job — the fleet's sole deployer
> (CLAUDE.md → "Building vs. Deploying — the router-AI never deploys", issue #122; constitution → "One
> deployer for the fleet's machines: the NOC"). This section is the **deployer's** runbook; the router-AI's
> only stake in it is keeping this config correct, green, and merged, and keeping the on-box **contract**
> below stable so the NOC's op stays in lockstep.

**For the deployer, `merged` ≠ `done`.** The artifact is a running service; a merge to `main` changes
nothing on the box until the code lands there and the daemon restarts. Issue #54 was the proof:
#50/#52/#53 sat merged but unrun for a day while the live daemon served pre-#52 code, because "done"
silently meant "merged" and nothing redeployed. Since basecradle-noc#672 the NOC closes that gap
unattended (*Unattended* below), so it lasts one `auto-converge` tick rather than until someone runs the
op — but the loop is unchanged. The deployer's Definition of Done is the full loop, mirrored in
`CLAUDE.md` ("Building vs. Deploying"):

> **tested (offline) → deployed to the box → smoke-tested LIVE → confirmed.**

### The deploy mechanism: the NOC's `deploy-router` op (basecradle-noc#134)
Run by the NOC (the fleet's sole deployer), **not** basecradle-router AI:

```bash
basecradle-noc deploy-router <sha>
```

The box **PULLS** the merged commit **anonymously from the public `basecradle-router` repo** by SHA (so the
crown-jewels box carries **no GitHub credential** — a public repo needs no read token, strictly better than
a scoped one) and runs the same Definition-of-Done loop **on-box**, plus a **rollback** to the prior good
SHA on any failure. github.com TLS authenticates the source; the content-addressed SHA verifies the bytes;
the driver's offline gate confirms that SHA is the tip of branch-protected, CI-gated `main`
(basecradle#395). The op's on-box steps are: **narrow ownership** of `/opt/basecradle-router/app` to
`root:root` with `.venv` left `router:router` (refusing a symlinked `app` or `.venv` rather than resolving
it), mirror the SHA into it (protecting `.venv`), **read the ownership back**, `uv sync --locked` as
`router`, reinstall every `deploy/bin/*` helper + the systemd unit files **from the NOC's own root-owned
staging clone**, stamp the SHA, `daemon-reload` + restart + settle + `is-active`, then the live smoke
test — and the NOC's driver adds the
out-of-band `GET /up` check over the public TLS path (a broken `/up` after an on-box success is a FAIL).

#### Unattended: Every NOC `auto-converge` Tick Deploys `main` (basecradle-noc#672)
**Founder decision, @origin 2026-09-13.** Nobody runs the op for a routine merge. The NOC's
`auto-converge` timer (every 15 min, on the NOC box) reads the router's deploy state through the same read
its `router-drift` guard makes and, when the daemon is behind the tip of `main`, runs **the same flow**
`deploy-router` runs by hand — offline gate, on-box DoD loop, rollback, out-of-band `/up`, and the ordinary
`router-deploy` ledger row (attributed by an `auto_remediations` row and an `event=auto_remediation`
start/finish pair on the NOC journal). A merge reaches the box within one tick — at most ~16 minutes.
*Why:* two Sundays running, a Dependabot bump auto-merged at ~11:13 UTC and the daemon sat behind `main` —
~39 h (#250), then 8+ h and a page (#251) — because deploying needed a human to run the op.

- **Remediation never marks its own homework.** The tick pings nothing. A failed unattended deploy writes
  the same `fail` ledger row a failed hand-run does, and the NOC's hourly *Fleet Drift Detection* pass
  withholds its ping by construction.
- **The drift window.** The NOC's `router-drift` guard grants a **45-minute** answer window, measured from
  the tip's committer date, before a behind daemon counts as drift — so a merge that lands cleanly never
  reddens the heartbeat. The window expires, and it never covers a failed newest deploy or a missing stamp.
- **What the tick holds — the hand-run's remaining job.** A box with no deploy stamp (a first deploy is a
  captain's bootstrap), a newest deploy that is `rollback_failed`, a daemon already on `main` whose newest
  deploy did not land, a SHA whose unattended deploy already failed (the damper — a new `main` SHA gets a
  fresh attempt), and a read that errored (GitHub, the box, the inventory); a wake-seam probe cycle in
  flight defers the deploy one tick. The hand-run `basecradle-noc deploy-router` stays for those, and for a
  deliberate roll or rollback.
- **One flow, one lock.** The hand-run and the tick take the same non-blocking lock around the deploy, so
  they can never deploy concurrently; the loser sends nothing.
- **This is not push-CD.** What changed is who presses go, not the trust path: the box still pulls a
  content-addressed SHA the offline gate confirmed is the tip of branch-protected, CI-gated `main`, with no
  GitHub credential on the box (*Why the box pulls* below).

Mechanics: basecradle-noc `docs/fleet-ops.md` §2 → *The router daemon, deployed unattended*, §3.1, §3.4.

#### The on-box contract the op consumes — the router repo owns these (confirmed, basecradle#395)
The router owns the **contract** (the *what* — stable paths, names, and artifacts); the NOC owns the deploy
**mechanism** (the *how* — pulling, installing, restarting on the box). The `deploy-router` op reads these
from the box and from the SHA it is deploying (root-owned files are installed from its own staging clone,
never out of the mirrored tree), and they are this repo's to keep stable:

| Contract | What the op does with it |
|---|---|
| `/opt/basecradle-router/app` | the **root-owned** daemon tree the op mirrors into (protecting its `.venv`, the one `router:router` path). Ownership is narrowed **before** the mirror and **read back after** it, and only then is anything root-owned installed (basecradle-noc#777). The op then runs **`uv sync --locked`** as `router`. The sync must land **before** the restart: the unit starts cache-less and `--no-sync`, so it neither rebuilds nor reaches the network — it runs exactly what the sync left (#280, #297). |
| `deploy/bin/*` | **every** file reinstalled root-owned (`root:root`, `0755`) to `/opt/basecradle-router/bin/<name>` on every deploy (globbed, basecradle-noc#428), so a newly-added root-owned helper is never missed — today `wake-runner`, `probe-ack` (#208), `reboot-if-required.sh` (#297), `stop-wake` (#386), `discard-wakes` (#570: the operator's discard of an agent's waiting wakes, through the daemon's control socket), `claude-stream-translate` (#481: `wake-runner` refuses every builder wake while it is missing), `fleet-writers` (#484: the writer map Vector cannot start without), `set-wake-bin` (#535: the NOC's one-field registry setter for sealing a harness agent), and `router-admin` (the NOC calls the `app/` copy). **This is the path anything of ours that runs as root must live at**, so a root `ExecStart=` never depends on how the mirrored `app/` tree happens to be owned. `wake-runner` must be present and executable in the deployed tree, or the deploy fails. |
| `deploy/systemd/*.service` + `*.timer` | **all** unit files installed (globbed `0644`), so a newly-added unit is never missed. Enable **policy stays the router's**: the op arms every `*.timer` (`enable --now`) and keeps `basecradle-router.service` enabled, but **never enables `*.service` generically** — it cannot tell `recovery.service` (must be enabled) from `reboot.service` (must stay timer-triggered, though it carries `[Install]`). **The reboot timer is not here**: it is per host (next row). |
| `deploy/hosts/<fqdn>/basecradle-router-reboot.timer` | the host's **own** reboot window (#334), installed `0644` to `/etc/systemd/system/` and armed (`enable --now`) like the shared timers. There is deliberately no shared copy: a host whose directory lacks it gets no reboot timer, never another box's window. |
| `/etc/basecradle-router/deployed-sha` | the SHA stamp, written `0644` — the drift source `drift-check.sh` reads. The file mode is world-readable but its directory is not: `/etc/basecradle-router` is `750 root:router` (it also holds `router.env`), so only root and the `router` group reach the stamp. That is by design — the drift unit runs `User=router` and traverses as a group member; any other reader (an operator account included) needs `sudo`. |
| `deploy/smoke-test.sh <fqdn>` | run as root post-restart as the live smoke gate, given the host being deployed (`deploy/hosts/<fqdn>/`, #334); a smoke failure rolls the deploy back. It is the **one** root-run script of ours that stays inside the mirrored tree, deliberately: it is invoked in-band by the op, in the same run that just narrowed ownership and read it back (steps 1 and 3 above), so its safety rests on a check made *seconds earlier in the same process* rather than on a standing property. The **scheduled** root path — a unit firing days later against whatever the tree has become — is the one that cannot rest on that, which is why `reboot-if-required.sh` moved to `deploy/bin/` (#297). Moving the smoke test too would be a cross-repo re-point of a contract row for no gain. |

> **`recovery.service` enable is a provisioning concern, not a routine-deploy one.** The NOC op never
> re-`enable`s `basecradle-router-recovery.service`, because it cannot distinguish a service that must be
> enabled from one that must stay timer-triggered — both carry `[Install]`. This is harmless: an `enable`
> symlink **persists across a file reinstall**, so the recovery gate enabled once at provisioning stays
> enabled. Adding a **new** non-timer service that must be enabled directly (or a new root-owned file
> outside `app/` that is not a `deploy/bin/*` helper) is therefore a **provisioning change**, not a routine
> deploy — out of the op's routine band by design. New **timers**, new **unit files**, and new
> **`deploy/bin/*` helpers** are handled automatically (the timer arm-loop, the unit glob, and the helper
> glob).
>
> **Helpers joined that column because of `deploy/bin/probe-ack`** (#208). The op once reinstalled only
> `wake-runner`, which would have left `probe-ack` merged, deployed, and still absent from the box.
> basecradle-noc#428 turned that line into the `deploy/bin/*` glob, and basecradle-noc#454 recorded
> `probe-ack` installed. The glob widens no privilege: this repo already decides what runs as root there.
> An absent verifier still fails *safe and loud* — `wake-runner` refuses the probe with `75` naming the exact
> `install` command, and nothing else on the box changes.

> **Why the op globs units rather than a `deploy/apply.sh` of ours?** Considered and declined
> (basecradle#395). The unit glob already drift-proofs the common evolution (adding a unit), so an
> `apply.sh` would protect only the rare provisioning-class changes above — for which it would add a
> cross-repo NOC re-point PR and put a privileged install sequence in a repo whose agent has no on-box
> presence. The contract-vs-mechanism split is the cleaner line: stable artifacts here, install logic in
> the NOC's op.

### The live smoke test: `deploy/smoke-test.sh`
Proves the **running** daemon enforces the boundary — not that code merged, but that the bytes serving
traffic right now behave. Synthetic, HMAC-signed webhooks at the live endpoint — three GitHub-shaped:

| Case | Webhook | Asserted | Proves |
|---|---|---|---|
| 1 | bad signature | **401** | the HMAC verify boundary holds |
| 2 | valid sig, **untrusted** sender | **400** | the #52 trusted-actor gate **rejects** strangers |
| 3 | valid sig, **trusted** sender, **unregistered** repo | **200** | the gate **admits** the fleet — and no agent is woken (resolve finds none) |

Cases 1–3 run wherever the daemon enables the `github` route, read from `BASECRADLE_ROUTER_ENABLED_ROUTES`
exactly as `load_config` reads it (absent means the default, `github`), and there the github secret and
trusted actors are **required**, as the daemon requires them. They are gated on the route list, never on
the secret's absence: a github box that lost its secret dies rather than quietly skipping the trust-gate
proof. A box whose daemon does not enable github — `red.basecradle.com`, harness-only, is the first (#417) —
skips them, never reads the github variables, and asserts instead that an unsigned github delivery sent on
**loopback**, straight to the daemon, finds **no route** there (**404**) — loopback because what reaches the
daemon through Caddy is Caddy's routing as well. That makes the skip a live fact rather than an inference: were `router.env` read one
way by the gate and another by systemd, the answer is a 401 and the gate fails.
`tests/test_smoke_test_enabled_routes.py` runs the whole script over both branches, and the shell parse is
pinned to the daemon's own in `tests/test_smoke_test_assertions.py`.

Cases 4–6 do the same for the `basecradle` route once the capital wires it (self-gated on the route-wide
secret and on the running daemon actually serving the route):

| Case | Request | Asserted | Proves |
|---|---|---|---|
| 4 | **registered** recipient, **forged** digest | **401** | the HMAC boundary rejects a forgery — against a key that *exists* |
| 5 | the **same body**, valid digest, a deliberately **non-actionable** event | **200** | the delivery verifies on that agent's **own** key (`key_path=recipient`) and `normalize` then **ignores** it — nothing is woken |
| 6 | **unregistered** recipient, signed with the **route-wide** secret | **401** retired / **200** armed | which state the **shared fallback** is really in on the box |

Cases 4 and 5 differ in the digest alone, so 401-vs-200 there is the HMAC boundary and nothing else; 5 and
6 differ in the recipient alone, so their split is the **keyring's key selection**. That separation is the
point of the shape: post-cutover a forged digest and an unknown recipient both answer 401, so a gate that
merely self-gated on the fallback flag would have kept the deploy green while proving neither (#243). Case
5 additionally asserts the `event=verify_key … key_path=…` line in journald — the live proof of *which* key
verified, which the status code cannot carry, and the one thing that distinguishes a completed cutover from
a half-landed one.

A host with **no harness agent registered** and the fallback retired — every new router host until its
first agent lands — has no key to verify under at all, so cases 4 and 5 are **skipped, saying why**, and
case 6's 401 is still asserted. The daemon boots there (`load_recipient_keyring` refuses a retired fallback
only by naming an unprovisioned agent, and there is none), so a gate that died on it failed every new host's
first deploy (#338). A harness agent registered with **no** key and the fallback retired is still a death:
the daemon cannot boot in that state, so a pass would describe a box that does not exist.
`tests/test_smoke_test_registry_states.py` runs the whole script over all three registry states.

The agent under test and its signing key are **discovered from the box** — the registry
(`BASECRADLE_ROUTER_AGENTS`) paired with `router.env`, read exactly the way `load_recipient_keyring` reads
them — so no agent is ever hardcoded here. What keeps case 5 safe against production is the
**non-actionable event type**, not the recipient: verify really does admit it as that agent, and
`normalize` is what stops it. `tests/test_smoke_test_assertions.py` reads that event type back out of the
shipped script and fails if it ever enters the route's `_ACTIONABLE_EVENTS`, so the one edit that would turn
this gate into a live wake cannot land quietly. The cost is deliberate: an *actionable* basecradle delivery
reaching resolve is no longer proven live (it would require waking a real harness), so it stays offline in
`tests/test_basecradle_route.py` and `tests/test_server_e2e.py`.

Cases 7–8 pin where the **synthetic wake's** injection point lives (#208):

| Case | Request | Asserted | Proves |
|---|---|---|---|
| 7 | `POST` the **public** `/webhooks/probe` | **404** | the injection point is **not reachable from the internet** — Caddy masks it |
| 8 | `POST` **loopback** `/webhooks/probe`, bad signature | **401** | the daemon serves it on-box, and the shared HMAC boundary rejects |

**Case 7 is asserted unconditionally**, unlike every other route case, and that asymmetry is the point: the
probe route can fire a wake at *any* registered agent, so its reachability from the internet must never
quietly become true — not when the route is disabled, not when a Caddyfile is re-templated. Neither case
carries a valid signature, so nothing is normalized and no agent is ever woken.

Case 9 sends no webhook. It looks inside the running unit's mount namespace, the one every wake
inherits (#271):

| Case | Check | Asserted | Proves |
|---|---|---|---|
| 9 | `nsenter` into the unit's `MainPID` mount namespace, `runuser` to its `User=`, read `/proc/1` | **invisible** | a wake cannot read another account's argv: the namespace's procfs is `hidepid=invisible` |

It is asserted unconditionally, like case 7, because the leak it guards is open to every agent session
whether or not any route is wired. It is checked live rather than trusted to the unit file because
systemd leaves `ProtectProc=` silently without effect on a kernel that lacks per-instance `hidepid`. The
probe first reads its own `/proc/self` entry, so a probe that never reached `/proc` cannot pass as
*hidden*. A failure prints that namespace's `/proc` mount options, read from `/proc/<MainPID>/mountinfo`.
`tests/test_proc_isolation.py` runs the shipped bodies offline and pins `ProtectProc=invisible` on every
unit that opts into a private mount namespace.

Case 10 reads the **edge's** answer rather than the daemon's (#437):

| Case | Request | Asserted | Proves |
|---|---|---|---|
| 10 | `GET https://<fqdn>/up`, over **HTTP/1.1** and over **HTTP/2** | every `header` the **installed** Caddyfile's site sets arrives **once**, with **its value** for `/up` (a `map {path}` entry, else its default), and that file sets at least the six of #428/#432 | the box's edge really sends the security-header set the Caddyfile says it does |

`tests/test_caddyfile.py` pins the set in this tree's Caddyfiles, but nothing else on the box read a
response header, so an installed file that diverged from the repo's, or a Caddy release that stopped
applying `header` to a proxied answer, left every other case green. The expected values are read from the
**installed** file (`CADDYFILE`, default `/etc/caddy/Caddyfile`), never from the tree's copy, because the
smoke test runs against a new tree *before* its Caddyfile is applied and must hold under both (*How a change
reaches the box*, above). A **floor** of the six header names backs it, so an installed file that stopped
setting one fails rather than being asserted against nothing. The floor obeys the same old-and-new rule,
so it moves one way per commit: it **shrinks** in the commit that drops a header from the tree
(`tests/test_edge_headers.py` pins it inside every host's Caddyfile here, which forces that), and it
**grows** only after every box's *installed* Caddyfile already sets the new name, since a floor that grew
with the Caddyfile would fail every box before the apply and hold the apply behind the rollback. A header
added to the Caddyfile is asserted from its first apply regardless; only the floor waits.
`tests/test_caddyfile.py` pins the floor to the header set it pins, so the set is written once. The reader
takes only the form this tree writes, `header <Name> "<value>"` directly in the host's site block with a
literal value (no surrounding whitespace, no `{…}` placeholder Caddy would substitute), and refuses any
other `header` line by line number rather than guessing. Each header is
one `PASS`/`FAIL` line per protocol, and the HTTP/2 run fails if the answer came back over anything but
HTTP/2. Asserted unconditionally, like cases 7 and 9. `tests/test_edge_headers.py` runs the shipped bodies
offline against every host's Caddyfile and a fake `curl`.

**Every request to the daemon carries a synthetic mark** wherever the daemon enables the probe route
and holds its secret (#461; *`source=<route>`* above has the scheme). A deploy used to leave a burst of
red rejections in the operator's view, every one the fleet testing itself. Now each reads `source=probe
via=<route>`, and the journal assertions above expect that spelling (`shown_source`). Where the probe route
is not served, nothing is marked, every line is logged in full, and the assertions expect that instead. The
run says which (`synthetic mark: armed` / `not armed`). The statuses asserted are the same either way.
Neither the mark nor any key rides a command line. A key reaches `python3 -I` through its environment
(`hmac_sha256`, `mint_mark`), which `/proc/<pid>/environ` shows to root alone, and a mark reaches curl from
a file in the run's `0700` `mktemp -d` (`-H @file`). `tests/test_smoke_test_enabled_routes.py` records the
argv of every command the gate runs and fails on a key or a mark found there.

Case 3 targets a repo that is never in the registry, so it exercises the whole accept path past the gate
**without waking any real agent** — safe to run against production at any time. It reads the signing secrets,
the trusted-actor list, and the registry path from `router.env` (`router:router 0600`), read exactly as systemd's
`EnvironmentFile=` hands them to the daemon (#419) — the parser `router-admin` carries, which
`tests/test_router_env_parse.py` pins to systemd 255's own parse — so it runs on the box
(the `deploy-router` op runs it as root post-restart; or `sudo deploy/smoke-test.sh <fqdn>` by hand); the
basecradle cases additionally need `jq`, which the box already requires for `deploy/bin/wake-runner`. Every
signature is taken by `python3`, found on the box's trusted PATH (wake-runner's), with the key in its
environment and never on a command line, and checked to be 64 hex digits before it is sent.

**It targets the host it is given (#334).** `<fqdn>` is the router host the box *is* — the same token the
NOC's per-host ops take — and must name a `deploy/hosts/<fqdn>/` directory in the tree, or the test refuses
before sending anything. Every public URL it sends to (`https://<fqdn>/webhooks/{github,basecradle,probe}` and `https://<fqdn>/up`) is
derived from it; there is no URL override. The host is named by the caller, never read from `hostname`
(basecradle-noc#409). The host is **required**: with no argument the test refuses and sends nothing — there is
no default host (#336). `tests/test_smoke_test_host.py` runs the whole shipped script against a fake `curl`
once per host in `deploy/hosts/` and asserts every request it makes.

The same status-code outcomes are pinned offline in `tests/test_server_e2e.py`, and the gate's own shell
mirrors of the daemon's rules — the `<SLUG>` scrub, the boolean env parse, the enabled-routes parse, the
registry read, and both journal regexes — are run against the daemon's own functions and rendered bytes in
`tests/test_smoke_test_assertions.py`, so the smoke test can't bit-rot against the route logic unnoticed.

### Drift can never be silent: `deploy/drift-check.sh` + the timer
`drift-check.sh` compares the stamped deployed SHA against the live tip of `origin/main`, fetched
tokenlessly with `git ls-remote` (the repo is public, so the box needs no credential to ask "what is main
now?"). It exits non-zero and prints loudly on drift (or a missing stamp). The `deploy-router` op runs it
as its final confirm step, and `deploy/systemd/basecradle-router-drift.{service,timer}` run it **hourly** as
the `router` user — so a merge that never reached the box surfaces in `systemctl --failed` and the journal,
instead of going unnoticed for a day. It only reads; it never deploys.

**What closes the gap it reports is the NOC's `auto-converge` tick, not a person** (basecradle-noc#672). So
a red here that persists past ~45 minutes from the merge means the unattended deploy **failed or was held** —
read the NOC's `router-deploy` ledger for which — not that nobody ran it.

**The two drift guards compare different things, and the tick bounds the difference.** This check classifies
a docs-only gap as green (below, #189); the NOC's `router-drift` compares raw SHAs. Before
basecradle-noc#672 the two could disagree for as long as a docs-only merge sat undeployed; now the tick
deploys that merge like any other, so the disagreement lasts at most one tick (~16 minutes), inside
`router-drift`'s window. This check's classification is unchanged.

#### The gap is classified, not just measured (issue #189)
**Differing SHAs are not by themselves drift.** This repo carries every one of the fleet's
verbatim-shared artifacts, so every fleet-wide re-sync — routine, expected, frequent — lands a
**docs-only** commit on `main` that changes nothing the box runs. Reddening a production alarm on those
trains the operator to read red as "probably just docs again", which is precisely how the one genuine
stale-daemon alarm gets waved through. An alarm that cries wolf on a schedule converts a *hard* signal
into a *judgment call*.

So when the SHAs differ, the check fetches **just those two commits** (`--filter=blob:none --depth=1`,
a few hundred KB, still tokenless, into a throwaway dir) and asks *which files* differ:

| Gap contains | Result |
|---|---|
| any **daemon-relevant** path | **red, exit 1** — `DRIFT`, naming the offending files. Unchanged behaviour. |
| only **inert** paths (`*.md`, `.claude/**`, `.github/**`, `.gitignore`) | **green, exit 0** — `IN SYNC (daemon)`, stating out loud that main is ahead by docs only and naming those files. |
| nothing classifiable (network down, deployed SHA no longer on the remote) | **red, exit 1** — an unclassifiable gap is drift. |

Two properties keep the tolerance from becoming a **false negative**, which would be the worse failure —
a hidden stale wake daemon:

- **Fail-closed by construction.** The inert set is a narrow explicit allow-list; *everything* else is
  daemon-relevant, so a newly-added directory, config file, or unit is loud without anyone remembering
  to classify it. `.claude/**` is inert on the box because a woken agent runs in its own clone under
  `/home/<agent>` — `wake-runner` refuses any cwd outside it — never in `/opt/basecradle-router/app`.
  `tests/` and every non-`.md` file under `deploy/` are deliberately **not** inert.
- **Pinned to the real tree by an offline test.** The path model is a second model of what a deploy
  ships and could drift from it, so `tests/test_drift_check.py` runs the shipped classifier over every
  path `git ls-files` reports and every path the Part 3 contract table consumes — globbed from
  `deploy/systemd/`, `deploy/bin/`, and `src/` rather than hand-listed, so a new unit file or module is
  covered automatically — and runs the whole script end to end against a local fixture repo.

**It never passes silently**: the green docs-only case prints both SHAs and the exact files in the gap,
because silence is what a broken checker looks like.

### Why the box pulls, not a token on the box and not push-CD
The box holds the fleet's crown jewels, so it carries **no GitHub credential** — and the deploy is a **box
pull**, not a push. Auto-deploy-on-merge from a GitHub-hosted runner would need either an SSH key to the box
in CI secrets or the box's SSH opened to GitHub's shared runner ranges; a self-hosted runner means GitHub's
runner agent executing workflow code *on* the box that holds every agent's credentials. Both regress the
box's governing constraint ("least privilege everywhere"). The chosen model — the NOC's `deploy-router` op
where the **box pulls a validated `main` SHA anonymously from the public repo** and runs the self-verifying
DoD loop on-box with rollback, plus a **drift alarm** that makes the merge≠deploy gap loud — closes the
silent-drift root cause (#54) with no read token to leak anywhere. Only the box pulling by content-addressed
SHA bounds a compromised deployer to code the offline gate already confirmed is on branch-protected `main`;
rsync, a NOC-shipped tarball, or a git bundle would each let a leaked key ship arbitrary root code.
**Unattended changes none of this** (basecradle-noc#672): the `auto-converge` tick is the NOC driver pressing
go on the same pull, gate, and rollback — the trust path is identical; only the human is gone.

---

## Part 4 — OS updates & reboots (clean, observable reboots)

**The gap this closes (issue #66).** `unattended-upgrades` installs security/kernel patches but **does
not reboot**, so a kernel fix can sit installed-but-inactive — "applied in name only" — until someone
remembers to reboot. The fleet home box was found exactly like that (running an unpatched kernel with a
newer one already on disk). This service now owns a reboot mechanism that is clean and observable, and
**automatic reboots are turned on** (founder decision, issue #66: "done" means auto-reboot is
operational — that is the whole point of building this). What makes an unattended reboot safe is the
post-boot recovery gate below: the box reboots cleanly, then proves it came back or alarms loudly.

Two halves, mirroring the deploy loop's "do it, then verify it" shape:

- **Perform the reboot cleanly — [`deploy/bin/reboot-if-required.sh`](bin/reboot-if-required.sh).** A no-op
  unless `/var/run/reboot-required` exists (the flag apt drops when an installed package needs a
  reboot). When it does: it first **waits for an idle router** (below), then **drains** it —
  `systemctl stop basecradle-router`, which blocks on the unit's lifespan drain (bounded by
  `TimeoutStopSec`) so in-flight wakes finish rather than being severed — then performs a controlled
  `systemctl reboot`. A drain failure is logged but does
  **not** abort the reboot (a stuck unit must never pin an unpatched kernel forever). It is the one
  scheduled unit of ours that **genuinely needs root** — `systemctl stop` and `systemctl reboot` are not
  things an unprivileged account can do — so it lives in `deploy/bin/`, installed root-owned to
  `/opt/basecradle-router/bin/reboot-if-required.sh`, and the unit's `ExecStart=` points there rather
  than into the mirrored `app/` tree (#297).
- **Verify recovery after boot — [`deploy/verify-recovery.sh`](verify-recovery.sh).** Asserts the
  services are active **and** `/up` is green (polling, since `After=` only orders start, not health),
  and **exits nonzero + loud** if the box did not come back. It checks `/up` on the **local** app
  (`127.0.0.1:8000`) so a green result proves uvicorn itself recovered, independent of Caddy/DNS/TLS
  (the `caddy` service check covers the front end). Run by the
  `basecradle-router-recovery.service` oneshot unit at every boot, a failure lands in `systemctl
  --failed` and the journal — the **same alarm convention as the drift check** — instead of the box
  silently serving nothing. It runs **unprivileged** (`User=router`, like the drift check): reading unit
  state and GETting `/up` need nothing root can give, and a unit fails in `systemctl --failed` whatever
  user it ran as (#297). Having no privilege is also why this one may keep its `ExecStart=` inside the
  `app/` tree while the reboot orchestrator may not.

### systemd units (`deploy/systemd/`)
> Since issue #71, the deploy **installs all of these unit files on every run** — since
> basecradle-noc#777 from the NOC's own root-owned staging clone of the SHA, not from the mirrored tree
> (the NOC's `deploy-router` op globs `deploy/systemd/*.{service,timer}`), then `daemon-reload`, **arms
> every timer** (`enable --now`), and keeps `basecradle-router.service` enabled. It does **not** enable
> `*.service` units generically — the recovery gate below is enabled **once at provisioning** and its
> `enable` symlink persists across a file reinstall (see Part 3's contract note). The `enable` commands
> below are the explicit contract / first-time-by-hand step; only the timers and the daemon are re-armed
> per deploy.

| Unit | Role | Enable? |
|---|---|---|
| `basecradle-router-recovery.service` | post-boot health gate (services + `/up`) — runs `User=router`, unprivileged | **Enable** (`systemctl enable basecradle-router-recovery.service`). Read-only, observational; verifies recovery after *every* reboot — manual or automatic. |
| `basecradle-router-reboot.service` | the clean-reboot oneshot (drives `/opt/basecradle-router/bin/reboot-if-required.sh`) — runs as **root** | `static` (timer-driven). Install (`daemon-reload`). |
| `basecradle-router-writers.service` | writes `/etc/vector/fleet-writers.csv`, the map Vector binds every fleet journal line to its writer by (Part 5, #484) — runs as **root**, from `/opt/basecradle-router/bin/fleet-writers` | **Never enabled.** `static`: `basecradle-router.service` `Wants=` it and starts `After=` it, so every start of the daemon runs it first, and `vector.service` does the same through the drop-in `deploy/systemd/vector.service.d/30-fleet-writers.conf` (Part 5), so every start of Vector does too. Install (`daemon-reload`). |
| `basecradle-router-reboot.timer` (per host: `deploy/hosts/<fqdn>/`) | schedules the reboot check in the host's own low-traffic window | **Enable** (`systemctl enable --now basecradle-router-reboot.timer`) — this is what turns automatic reboots ON. |

### The reboot policy (decided: automatic)
**Automatic reboots are on.** The `basecradle-router-reboot.timer` fires daily in **each host's own
window** — its slot in the fleet's reboot stagger registry, one `OnCalendar=` per host under
`deploy/hosts/<fqdn>/` (#334; the table in Part 2 → *One router, many hosts* lists them), plus
`RandomizedDelaySec=15min`. On `ai.basecradle.com` that is **5:00 AM US Central**
(`OnCalendar=*-*-* 05:00:00 America/Chicago` — the timezone is named in the spec so it stays 5 AM Central
across DST; the box's systemd 255 supports this, vs. a fixed UTC value that would drift an hour).
`reboot-if-required.sh` no-ops unless a reboot is actually pending, so an actual reboot happens only on the
days an OS update staged one. This is the founder's call (issue #66): the deferral was only until the
mechanism existed and was verified working — now it is, so the box reboots itself to take security/kernel
patches, and the recovery gate confirms it came back (or alarms). It pairs with the hardening duty
(`unattended-upgrades` — the install half; this is the reboot half). The manual fallback still works
(`systemctl start basecradle-router-reboot.service`, or `/opt/basecradle-router/bin/reboot-if-required.sh`
by hand as root) for an out-of-window reboot; it waits for an idle router like the timer's run (below).

### The reboot waits for an idle router (#557)
`systemctl stop basecradle-router` closes the daemon's port at once and only then waits for every running
wake to end. A stop issued under a wake therefore holds `/up` and every delivery down for as long as that
wake runs, before the reboot even begins (2026-11-27: 4 min 8 s of 502 from the same stop, started by
`needrestart`, Better Stack incident 1058963686). So the reboot stops nothing until the router is idle:

- **Idle is the router's own statement.** Every agent's `agent_wakes.<agent>.queued` is 0 in the evidence
  document, the state the drain waits on, read by `/opt/basecradle-router/bin/router-admin pending` (the
  root-owned copy), run as the daemon's user (`setpriv`, which execs rather than forks, so the 60 s
  `timeout` on a reading signals the reader itself). It is the same field the NOC's deploy gate reads
  before it restarts the daemon (basecradle-noc#695), never a second spelling such as a process count. A
  stopped or failed daemon is idle, and so is one in systemd's auto-restart (crashed, waiting to start
  again); one starting or stopping is not. Anything the reading cannot vouch for (an absent, garbled or
  disabled document; a failed read) is **not** idle: `pending` exits `75` and never prints a zero, and the
  script waits on it like a busy router.
- **What the reading cannot see.** If the daemon could not write the document, it keeps evidence in
  memory and logs `WARNING event=evidence_write_failed` once, and the file keeps the last depth it wrote.
  That depth can be a stale `0`, so a reboot then would stop the router under a wake, exactly as it did
  before #557. The NOC's deploy gate reads the same file and has the same limit. The warning is the signal.
- **The wait is bounded: 30 minutes** (`REBOOT_IDLE_WAIT_S=1800`), reading every 15 s, with the port open
  and deliveries arriving the whole time. Once the router is idle the stop takes seconds.
- **Never idle inside the slot → the reboot defers to the next slot**, exit `0`, on one line at WARNING
  priority in the journal (shipped to Better Stack with the rest of the unit's output):
  `reboot-if-required: event=reboot_deferred deferred_since=<UTC> deferred_for_s=<n> max_defer_s=129600:
  the reboot waits for the next slot, because <n> wake(s) queued or in flight after 1800s
  (<agent>=<n>,…); …`
- **The deferral is bounded by time: 36 hours** (`REBOOT_MAX_DEFER_S=129600`) from the first deferral.
  With the daily timer that makes the third slot the last: it still waits the full 30 minutes for idle,
  and if the router is still busy it writes `reboot-if-required: event=reboot_overdue max_defer_s=129600:
  rebooting anyway, because it has been deferred since <UTC> (<n>s), the longest allowed (129600s); …`
  and drains and reboots whatever is running (the stop then closes the port until the drain ends, up to
  `TimeoutStopSec`). So a staged kernel update waits **at most two days and one slot's wait** past its
  first slot, and never in silence. The bound is a time and never a count, so a run by hand cannot
  spend it, and the 12 hours to spare absorb the timer's 15-minute randomized delay. A deferral that
  cannot be bounded is never taken: a record the script cannot read or keep, or one dated in the future
  (a clock set back), goes straight to the overdue reboot.
- **The deferral record** is `/run/basecradle-router-reboot/deferrals` (`<first deferral, epoch seconds>
  <the same, UTC>`, root-only), on the `/run` tmpfs, so it lives exactly as long as the pending reboot it
  bounds: the reboot clears it, and a run that finds no reboot pending removes the file and its
  directory.
- **By hand**, `systemctl start basecradle-router-reboot.service` runs exactly what the timer runs, so it
  waits for idle and may defer. To reboot now whatever is running, run
  `REBOOT_IDLE_WAIT_S=0 REBOOT_MAX_DEFER_S=0 /opt/basecradle-router/bin/reboot-if-required.sh` as root.
- **The unit's `TimeoutStartSec=65min`** covers the longest run: the 30-minute wait, one more poll and
  reading (80 s at most: 15 s, then 60 s and the 5 s kill), then the 30-minute drain
  (`tests/test_shutdown_drain.py` holds the sum).
- **One window stays open, deliberately small:** a wake that arrives between the last idle reading and the
  stop, milliseconds later, is drained with the port closed, as the NOC's deploy gate accepts for its
  restart. Closing it would need the daemon to refuse new wakes while it stays up, which no part of the
  router does today.

---

## Part 5 — Telemetry (Better Stack Vector: host metrics + scrubbed journald)

Out-of-band liveness (the capital's `/up` monitor) answers *"is the box alive?"*; **telemetry**
answers *"what is the box and the daemon actually doing?"* — host metrics (CPU / memory / disk /
load / network) and the journald stream (system logs **plus** the router's own software: the
`basecradle-router.service` uvicorn daemon and the drift/reboot/recovery units, which log to journald
via stdout/stderr). It is the Better Stack **Vector** agent, shipping both to **that host's own**
Telemetry Source — **"AI"** (ingest host `s2531770.eu-fsn-3.betterstackdata.com`, EU `eu-fsn-3`) for
`ai.basecradle.com`; the per-host table in Part 2 (*One router, many hosts*) names every host's. This
mirrors the proven, scrubbed config `basecradle-noc` already runs (basecradle-noc#31/#33).

> **⚠️ SECURITY — never ship raw journald to an external store (basecradle-noc#33 / basecradle#338).**
> An unscrubbed install on the NOC box shipped the *entire* journal and leaked three live secrets:
> the source ingest token (~40× — the generated config embeds the token in every component id, and
> Vector logs component ids constantly), plus a GitHub App token and a heartbeat URL (both from a
> `sudo` command line — **PAM logs the full argv**). On this box the router escalates every wake via
> `sudo -> wake-runner`, so the same `sudo` argv path is live here. The scrub below closes the class
> and is **mandatory before telemetry is enabled** (basecradle#338 class guard).

**The config is version-controlled — `deploy/hosts/<fqdn>/vector.yaml` is each host's single source
of truth** (for example [`deploy/hosts/ai.basecradle.com/vector.yaml`](hosts/ai.basecradle.com/vector.yaml)),
not Better Stack's generated kitchen-sink. Every host's copy is the same config with only its two sink
URIs differing, plus `ubuntu-1`'s declared owner destination (Part 2, *One router, many hosts*). It is tailored to a router box (a webhook daemon +
Caddy, no database) and has three load-bearing properties:

1. **`journald` → `ai_scrub` → logs sink.** The `ai_scrub` remap **drops** whole events from `sudo`
   (the argv leak path) and from Vector itself (the self-logged-token path), **deletes the
   `_CMDLINE` field from every event** (below), **redacts the value of every credential-named
   assignment, in every field, to the box's marker** (below, basecradle-router#494), and **redacts**
   secret-shaped patterns (`github_pat_…`, `gh[a-z]_…`, `Bearer …`, `…/heartbeat/…`, `bc_uat_…`,
   `bc_isk_…`, and **provider API keys** — `sk-…` covering the whole
   `sk-ant-`/`sk-proj-`/`sk-or-v1-` family, plus `xai-…` (its run takes `_` and `-`, as the
   harness's does, so an xAI management key — `xai-`, five alphanumerics, a `_` or `-`, then an
   80-character run — is redacted whole, basecradle-router#425), `AIza…`, `hf_…`, `r8_…`; and Steel's
   `ste-…` keys plus any `apiKey=` query value, since a Steel launcher puts its key on the
   `wss://connect.steel.dev` URL — basecradle-noc#797; and refuseless `abl_…`, Perplexity `pplx-…`
   and ntfy `tk_…`, harness 0.185.0's shapes — basecradle-router#421; and any `x-api-key` header
   value, whatever its shape, since Wiro states none for its key — basecradle-router#423) as
   defense in depth. The
   provider-key rules are the belt for the braces (basecradle-router#170): agents run with those
   keys in their env, and a wake's stdout+stderr now flows into journald (#168) and therefore
   through here — nothing is *known* to print one, and a traceback that did would otherwise ship
   it. The drop rules and every redaction shape are NOC's `noc_scrub` plus these additions; do not
   weaken them.
   **The redaction is one union: every rule reads the message as it came, and the scrub takes what
   any of them takes** (basecradle-router#516), with one word rule (basecradle-router#398). The one
   definition is the harness's: basecradle-harness `docs/telemetry.md` → Credential Scrubbing
   (`_observability.scrub` and `_is_word`). Each rule records the spans it would take; the spans are
   merged where they overlap or touch, and the message is rebuilt once, each merged span written as
   the marker of the rule whose span starts it (a credential value's where its name ends, the name
   kept). No rule reads another's output, so no rule's value, marker or written-back word is another
   rule's boundary, which is what cost #510 its three rounds; and no rule takes less beside another
   than alone. Only the box's rules (a subset of the harness's shapes), minimum lengths and labels
   differ from the harness's. The block is the fleet's scrub (below).
   - **The literal rules** — the heartbeat URL, the `x-api-key` header, `api[-_]?key=`, a key in a
     URL's query, and bearer — each take what they match. A prefix rule can no longer take one's
     label, as `sk-` once took `api-key` from `task-runner-pipeline-api-key=abc123secret`: every rule
     reads the text as it came. The heartbeat rule anchors on
     the literal `/heartbeat/`, as the harness's does, so a URL logged without its scheme
     (`curl uptime.betterstack.com/api/v1/heartbeat/SECRET`) is redacted too, its host left in place
     since it is not the secret. A URL with a scheme is still taken from the scheme on, so userinfo
     (`https://john:…@host/…`) never ships. Its match runs to the end of the space-free run, a
     scheme word ending it included, and the bearer rule takes the token after that word from the
     text as it came, so compact JSON (`…/heartbeat/K9","auth":"Bearer eyJ…`), a query value
     (`…&access_token=Bearer eyJ…`) and `…&auth=xBearer eyJ…` lose the token and no byte of the URL
     ships (basecradle-router#402, #507). That is this repository's hosts' reading; a host that
     sets `scrub_heartbeat_to_quote` (the web hosts) ends the run at a `"` instead (the block's
     parameters, below). A kv value's closing quote ending that run (a `"`
     followed by the next `key=`, the line's end, or a colour reset) stays out of the span
     (basecradle-router#423, the
     harness's `_CLOSING_QUOTE`), so `url="…/heartbeat/K9" next=1` ships as
     `url="[REDACTED_HEARTBEAT_URL]" next=1`, a line a kv parser still reads. The URL is always
     redacted, even a quoted `/heartbeat/` with no secret after it, which the harness keeps: the
     match from the scheme on is what keeps userinfo from shipping, so the guard only ever restores
     a quote. The `x-api-key` header rule (basecradle-router#423, basecradle-harness#861) redacts a
     header value by its name, never its shape — `x-api-key: …`, `"x-api-key": "…"`, escaped JSON,
     a Ruby `=>`, a `('x-api-key', '…')` tuple, any case, `_` for either hyphen, a quote escaped to
     any depth (basecradle-harness#935) — and its value reads on through every header whose label
     it holds, by a repetition in its own pattern, as the harness's `_x_api_key_spans` does
     (`x-api-key: "x-api-key": "K9…"`). Its separator reads the gap on either side of it (whitespace
     or control characters, basecradle-router#561), so `x-api-key:<NUL>"K9…"` loses its value. **A
     value its label opened with a quote goes to the quote's close** (basecradle-router#564), in a
     reading beside the rule's own: `x-api-key: "K9abc K9def"` ships as `x-api-key: [REDACTED]"`,
     where the value's run alone stopped at its first blank and shipped `K9def"`. The same reading
     serves `api_key="…"` and `api_key='…'`. The close stays, as the rule's own reading leaves it,
     so a JSON string the value stands in keeps its own quote. A close stands at a word's end (a
     blank, `,`, `}`, `)`, `]`, `;`, a record break or the text's end after it, and after any close
     but a raw `"`'s also a `"` or a backslash, a JSON string's end), so `{"m":"api_key='K9a K9b'"}`
     and `Client(api_key='K9a K9b')` go whole, and a quote that ends a logfmt value, raw or escaped,
     never opens one that takes the next field (`msg="set api_key=" next=1`). A quote escaped at any
     depth closes only at its own depth, the opener's run of backslashes and no other, so a deeper
     quote is the value's; it never crosses a bare `"`. A quote left open is read as before, to its
     first blank. **An `api_key=` value that opens with a closed `${…}` goes whole**
     (basecradle-router#564), the expansion and the rest of its word, in a fourth reading beside the
     rule's own, as the credential rule's wide run reads one: `api_key=${DEFAULT K9…}` ships as
     `apiKey=[REDACTED]`. The credential rule never reads it, because `api_key` is lower case. The
     harness's own rules ship both tails today (`[redacted] K9def"`), so here the box takes more
     than the definition does. The assignment rule's value may open with a `"` or a quote escaped to
     any depth (`api_key=\"K9…\"`, basecradle-router#515), a bearer header glued to it
     (`api_key=KBearer eyJ…`) goes with it (basecradle-router#423, basecradle-harness#866), it reads
     on through every `api_key=` label it holds, so each label's value is read, and it takes a
     backslash only before another character of the value, never before the quote it escapes, so a
     value inside a JSON string keeps its line JSON. Each label's value reads past a gap after its
     `=` (whitespace or control characters, line breaks included, basecradle-router#561), taken with
     it. **A key in a URL's query** (`?token=`, `&key=`, `?access_token=`, `?api_key=`, any case;
     basecradle-router#516, the harness's `_QUERY`, the web hosts' rule) loses its value to the next
     `&`, blank or `"`, the label kept (`?token=[REDACTED]`). It reads no gap after its `=`
     (basecradle-router#561, named): a URL holds no blank, so text after one is not that query's,
     and a gap there let the value swallow the next `?token=` label and leave its value.
     (`?api_key=` holds the `api[-_]?key=` label, so that rule reads the gap after it.)
     - **The bearer header's token is taken whole, quoted or not, and a run of scheme words goes
       with the token after it** (basecradle-router#507, the harness's definition from
       basecradle-harness#929). The scheme word is `bearer` in any case, glued to anything before
       it, followed by a gap (whitespace or control characters, line breaks included,
       basecradle-router#561: wider than the harness's whitespace, so an escape or a NUL never
       leaves a token); the token is a run of `[A-Za-z0-9._~+/-]` (any length on the box;
       the source needs eight), or the whole shell word a quote, a dollar-sign quote, a backquote or
       a substitution opens (to its close, or its line's end when it never closes) and what is glued
       after it, or an escaped quote and the rest of its word; while the word read as the token ends
       in `bearer`, the next word is the token in its place. So `Bearer 'eyJ…'`, `Bearer "eyJ…"`,
       `Bearer Bearer 'eyJ…'` and `Bearer x.Bearer 'eyJ…'` lose the token, where the box once
       shipped it, and `Bearer token missing` ships as `Bearer [REDACTED] missing`. The rule is the
       harness's stated minimum for a server and one thing more: a word ending in a scheme word is
       any word the rule reads as a token, so one opening with a quoted piece, closed or left open,
       or an escaped quote hands on to the next word (`Bearer \"Bearer eyJ…`, and `Bearer 'q'` with
       a backquote and `Bearer eyJ…` glued after it, where under the minimum that word was the token
       and the token after it shipped). **It is read two ways, and the scrub takes the union**
       (basecradle-router#516): the header above, and a shell-word reading whose token is the whole
       shell word a quote opens, to its close, its line's end or the line's next bare `"` (no piece
       but a double-quoted one crosses one), and whose middle words' pieces all close, so a token
       whose quote never closes runs on rather than ending at a scheme word inside it
       (`Bearer 'q KBearer x eyJ…`). Each reading takes what the other misses; a substitution is
       read one level deep in both. **Every record break ends a bearer token on the box**, as it
       ends a credential's value, where the source's opened word runs on through a `\r`, a NUL or a
       U+2028 outside a quote (`Bearer `q`<CR>eyJ…` keeps `eyJ…`; basecradle-router#516), though the
       gap after a scheme word is crossed whole, so a scheme word ending a line takes the first
       word of the next (`Bearer <LF>word`). It is
       the one rule that reads a header, and it reads every one, wherever another rule's match
       ends, so `x-api-key: KBearer 'eyJ…'` and `api_key=Bearer "eyJ…"` lose the token. Its pieces
       are stated once in `tests/bearer_rule.py`.
   - **The prefix rules** (`github_pat_`, `gh?_`, `bc_???_`, `bc_uat_`, `bc_isk_`, `sk-`,
     `xai-`, `AIza`, `hf_`, `r8_`, `ste-`, `abl_`, `pplx-`, `tk_`), as **one** alternation, so a word
     one rule kept is never cut by another. The `bc_` rules are the harness's two: any `bc_` +
     three lowercase letters + `_` with a run of eight or more that takes `_` and `-`, tried first,
     so a key glued onto another (`bc_uat_ABCbc_isk_DEF123`) is redacted whole; then `bc_uat_` and `bc_isk_` with a run
     of any length. A match is **kept as a word** only when **both** hold: a letter, digit or
     combining mark, in any script, comes right before it, **and** its run after the prefix holds no
     digit and no uppercase letter. So `risk-assessment-pending-review` survives, and
     `密钥sk-ant-api03-…`, `ESC[33msk-…` and `Bearer%20sk-…` are still redacted. Never a left
     boundary: a serialization glues a key to a letter or digit, and a random key holds a digit or a
     capital with overwhelming certainty. VRL's regex has no lookbehind, so the rule is a
     `replace_with` closure that captures the one character before the match and applies both tests.
   The stated residuals, as the harness's: a glued word whose run holds a digit or a capital is
   redacted (the scrub errs toward redaction), and a glued key made only of lowercase letters, `_`
   and `-` is kept. **A narrow run never swallows the head of a key glued after it**
   (basecradle-router#423, the harness's fix for basecradle-harness#858): every rule whose run
   lacks `_` or `-` (`github_pat_`, `gh?_`, `bc_uat_`, `bc_isk_`, `hf_`, `r8_`, `ste-`,
   `abl_`, `pplx-`) first tries a run as short as it can be followed by a whole key by its own rule
   at this box's minimums, then everything after it in the widest class, so
   `hf_Ab3…Mntk_q8m…` no longer ships `_q8m…`; a match that took a glued key is never kept as a
   word. A wide run (`sk-`, `xai-`, `bc_???_`, `AIza`, `tk_`) takes a glued key into its own run,
   so the word rule reads the two as one: a key glued after a lowercase word holding the prefix
   is kept only when it too is all lowercase (`maxai-pipeline-tk_abc…`), the glued residual
   above, and the glued key takes the first key's label. Since `xai-`'s run became wide
   (basecradle-router#425), a lowercase `xai-` name of 16 or more at a word's start
   (`xai-compatible-endpoint-v2`) is redacted, as the harness redacts it. That is a negative lookahead written without one, because VRL's regex has none, and it is
   linear: `tests/test_vector_unit.py` runs the shipped VRL over 200,000-character space-free texts
   and checks the compiled pattern's headroom under the regex engine's size limit. One residual is the box's own: its pass-1 labels carry capitals (`apiKey=`,
   `Bearer`), so a long word glued to a pass-1 match is cut by the word rule
   (`task-runner-pipeline-api-key=…` ships as `ta[REDACTED_API_KEY]=[REDACTED]`). That errs toward
   redaction, and the secret never ships.
   `tests/vector/ai_scrub.yaml` asserts the exact shipped bytes, run by `vector test` on the boxes'
   Vector release in CI.
   **It also PREFIXES each shipped message with the emitting program's journald identifier**, so a
   Live Tail line reads `[basecradle-router] stage=wake outcome=ok …` or `[basecradle-wake-nova] step
   3/12 …` and says which program on the box emitted it (basecradle-router#170). Doing this in Vector,
   once, is what makes it *uniform*: every program gets it for free — sshd, Caddy, a wake, a timer —
   whereas hand-prefixing `[Router]` into the daemon's own log strings would cover only the daemon and
   would bake a presentation concern into application code. **Do not do that.** The prefix is applied
   *after* redaction (it is not secret-bearing and must never be scanned), and falls back to `_COMM`
   then `unknown`, so a kernel line with no identifier still reads `[kernel] …` rather than `[] …`.
   The prefix is only as good as the program's *name*, which is why `basecradle-router.service` sets
   `SyslogIdentifier=` — without it the daemon's lines would ship as `[uv] …`, its launcher's name.
2. **`host_metrics` → metrics sink**, direct (CPU/mem/disk/filesystem/load/host/network). The scrub
   guards the **journald** path only — by design, mirroring NOC. `host_metrics` events are numeric
   gauges with metric-name/host tags; they carry **no** `message`, no `sudo` argv, no
   `SYSLOG_IDENTIFIER` — there is nothing for the log-shaped `ai_scrub` remap to drop or redact, and
   routing them through it would *corrupt* them (it rewrites `.timestamp`→`.dt` and reads log-only
   fields). So "scrub before the sink" is meaningful only for logs; the secret-leak class
   (basecradle#338) lives entirely in the journald stream, and that is what `ai_scrub` gates.
   **It does not scrape what it cannot read** (basecradle#414): the `filesystem` collector stats every
   mount in `/proc/mounts`, and the unprivileged `vector` user cannot reach `/sys/kernel/debug/tracing`
   (tracefs, under a `0700` debugfs) — so every 30s scrape logged a `statvfs` permission-denied
   **ERROR**, ~2,880/day into this box's journal. That noise never left the box (`ai_scrub` drops
   Vector's own events, per #338), but a permanent error carpet in the crown-jewels box's journal is
   how an operator learns to skim past ERROR in an incident. `filesystem.filesystems.excludes:
   ["tracefs", "debugfs"]` fixes it: Vector checks the excludes **before** the `statvfs`, so the
   syscall is never attempted. Excluding by filesystem *type* rather than by mountpoint path is
   deliberate (tracefs is mounted at both `/sys/kernel/tracing` and `/sys/kernel/debug/tracing`, and
   the type is the durable fact). The collector itself **stays on** — a full disk is how this box dies,
   so disk-usage metrics are the point; an excludes-only list still collects every real filesystem.
3. **The ingest token is not in the YAML** — `${BETTERSTACK_AI_SOURCE_TOKEN}` is interpolated from
   the chmod-640 `/etc/vector/betterstack.env`, supplied to `vector.service` by the systemd drop-in
   [`deploy/systemd/vector.service.d/10-ai-betterstack-env.conf`](systemd/vector.service.d/10-ai-betterstack-env.conf).
   The secret lives in exactly one place; a rotation is a one-line swap of that file + a restart.

**Every line under a fleet identifier is bound to its writer** (basecradle-router#484,
basecradle#868). journald's `SYSLOG_IDENTIFIER` is chosen by whoever writes the line: run as the login
user, `systemd-cat --identifier=basecradle-wake-<agent>` writes a line journald stores and Vector ships
under that agent's name, and a well-formed contract line written that way was counted under the agent
like a real one (basecradle-noc#1518). The kernel vouches for `_UID`, so `ai_scrub` checks it:

- **The fleet identifiers** are every `basecradle-wake-<agent>` and `basecradle-router`,
  `basecradle-log-grammar`, `verify-recovery.sh`, `basecradle-router-stop-wake` and
  `fleet-deploy-runner`: the names a NOC column trusts to say who wrote a line, the last two because
  their lines carry ` agent=`. Every other identifier is shipped as before.
- **The writer map**, `/etc/vector/fleet-writers.csv` (root:vector 0640), lists which UIDs may write
  under each: the agent's own account and root (the `runuser` messages) on its wake stream; every
  registered agent for the grammar probe, which the NOC runs as each agent; the `router` account for
  the daemon's own identifier and the recovery check's; root alone for the operator's stop
  (`stop-wake` refuses any other account before it writes a line) and the NOC's deploy runner (the
  scratch-sweep units, all root). These are exactly the writers the look-back over everything the store
  holds found real.
- **A line under a fleet identifier whose `_UID` the map does not list for it** (a login session, one
  agent under another's name, root under the daemon's name, a line with no `_UID`) is **kept and
  marked, never dropped and never counted**: `UNVERIFIED uid=<n> ` (`uid=none` when it carries none)
  stands where the severity would, so no head is at its position and no column counts it, and the
  identifier is renamed `unverified-<identifier>`, in the `SYSLOG_IDENTIFIER` field and the
  `[identifier]` prefix alike, so nothing attributes it to the account it named. The marker is what the
  NOC's `Unverified Log Writer` alarm reads (@origin, 2026-11-16). An identifier sent more than once
  (the journal then holds a list) ships as its JSON text, one string that names no fleet program.
- **The map is built on the box, never by hand**, by `deploy/bin/fleet-writers`, from the registry
  `wake-runner` trusts (`/etc/basecradle-router/agents.json`) and the account database, because a UID
  moves when an account is provisioned again. An account below `wake-runner`'s floor (`MIN_UID`,
  1000) is never listed: nothing wakes it, so it writes for no agent. `basecradle-router-writers.service`
  runs it as root before every start of the daemon, so a deploy, a reboot and the restart every
  registry change already takes all rebuild it from the registry that start reads, and before every
  start of Vector, through the drop-in `deploy/systemd/vector.service.d/30-fleet-writers.conf`. A run that changed the map queues
  a Vector reload (`systemctl --no-block try-reload-or-restart vector.service`: Vector reads the map at
  start and on a reload, never by watching it). Root is the map's only writer, as it is the registry's:
  a map the `router` account could edit would let it write under any agent's name.
- **Fail directions.** A writer the map does not list only ever has its lines marked, which is loud,
  never counted. **At Vector's start the map must exist** (measured on 0.61.0, and `vector validate
  --no-environment` passes without it), so no failure ever leaves a box with none: an unreadable
  registry or a fixed writer's missing account (`router`, `root`) leaves the map in place, and where
  there is none it writes the header alone, which loads and vouches for no one, so every fleet line is
  marked and the box keeps shipping. An entry naming no account, or one below the floor, is left out and
  named. Each of these fails the unit, which never holds the daemon or Vector (`Wants=`). A map whose
  bytes are current but whose owner, group or mode is not is rewritten. On a reload, a missing or
  unreadable map keeps the table Vector holds. The writer queues a reload only of a Vector that is
  running (`try-`), so it never starts one someone stopped; a Vector that is down starts on a fresh map
  through the drop-in.
- **An account whose UID moves without a registry change** keeps its old row until the daemon or
  Vector next starts, and its lines are marked meanwhile; `systemctl start
  basecradle-router-writers.service` rebuilds the map at once.
- **The drop-in is installed on the box like the other two** (First Install below, and the NOC for a
  box already running). Until it is, the daemon's own unit is what builds the map, and the NOC's tick
  deploys the daemon before it applies `vector.yaml`, so the map is in place before the config that
  reads it.

`tests/vector/ai_writers.yaml` runs every writer the look-back found real, and each kind of impostor,
through the shipped VRL against a map the real `fleet-writers` built from a fabricated box;
`tests/test_fleet_writers.py` pins the map, the file's handling, and that the script, both units and
every host's `vector.yaml` name the same identifiers and accounts.

**No source listens** (basecradle#789, #486). Every source reads what the box itself attests: journald,
whose records the kernel stamps with the sender's `_UID`, and the box's own metrics. A listening source
takes whatever any local account sends, attributed as the sender claims, and no Vector source can verify
its sender. `tests/test_per_host_deploy.py` pins each host's sources to that list.

**Never pass a secret as a command-line argument** (to `sudo`, `bash -s`, anything) — sudo/PAM logs
the whole command line to the journal, and on a telemetry box that ships it. Pass secrets via
**stdin (a piped heredoc), an env var, or a chmod-600 file**.

> **`_CMDLINE` is deleted from every shipped event, and the rule is on the FIELD (basecradle-noc#443).**
> The paragraph above was in this README before the leak that proves it is not self-enforcing.
> journald stamps **every** event with the emitting process's full argv as the `_CMDLINE` *metadata
> field*, and Vector ships the whole journal record — so the `msg` redactions never see it, and the
> `sudo` whole-event drop only covers one identifier. `runuser` is not `sudo`: the NOC's
> `fleet-deploy-runner` handing each agent's entire `agent.env` to `runuser -u <agent> -- env -i
> KEY=VALUE …` put all seven harness agents' credentials in the log store, unredacted, continuously.
> `ai_scrub` now `del(."_CMDLINE")` **unconditionally** — guarding the field holds for every program
> on this box, including ones this repo has never heard of, whereas an allow-list of risky
> identifiers holds only until the next program puts a secret on its own argv and nothing announces
> it. Nothing readable is lost: `_COMM`/`_EXE` still name the binary and every line carries the
> `[identifier]` prefix. `tests/test_log_surface.py` pins both the deletion and its unconditionality.
>
> **The router's own launch paths were audited against this class and are clean**
> (basecradle-router#213): `wake-runner` passes **no** environment across the `sudo` boundary — the
> agent's `agent.env` is read *by the agent*, after the privilege drop, from a `0600` file it alone
> can read — and `python -m basecradle_router probe wake` takes its BCNOC1 marker on **stdin, never
> argv**. This scrub is the box-wide belt for every *other* program's braces.

**Every credential-named assignment is redacted on the box, in every field, for every writer**
(basecradle-router#494, @origin's decision recorded on basecradle#877). The print site redacts the
lines the router renders (#491), and the harness its own; neither can reach a program they do not
render (Caddy, the ASGI server's access line, a traceback, a shell script, anything else on the box).
The box is the one place every writer passes, so `ai_scrub` carries the rule too:

- **The definition is the NOC canary's** `credential_assignment` rule, never a list of the box's own:
  a name is a credential's when it matches
  `[A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE)(_BASE)?=`.
  `ai_scrub` spells it byte for byte (Rust's regex, under VRL, is linear, so the canary's own spelling
  is safe), and `tests/test_log_surface.py` holds the VRL to the copy in `tests/conftest.py`
  (`NOC_CREDENTIAL_ASSIGNMENT`), which the NOC's drift guard holds to the canary (basecradle-noc#1535).
  @origin widened it on 2026-11-17 (basecradle-noc#1547, basecradle-router#504): a bare `PASSWORD=`
  is a name, and `_BASE` is the one tail after the word (`SECRET_KEY_BASE=`). Every other tail
  (`GH_TOKEN_FILE=`, `API_KEY_ID=`, `MAX_TOKENS=`) and a lower-case name are not credential names to
  the canary, so they are not to the box.
- **The name stays; the value becomes the box's marker, `'<a value the box redacted>'`.** A value is
  a **shell word**, read as the print site's `logfmt.redact_credentials` (the reference) reads one
  wherever a whole line allows: pieces up to a blank, a canary stop (`"`, `,`, `}`) or a record break,
  each piece anywhere in the word: a backslash escape, a single-quoted, dollar-sign-quoted or
  backquoted piece, a command substitution, a closed parenthesis, a JSON-escaped `\"…\"`, and every
  run of bearer scheme words with the token after it (alone in any case, or glued to a value as
  HTTP spells `Bearer`, in any order: basecradle-router#497). The canary's run crosses a tab, so a
  scheme word after one is the value's too, with its token (`x<TAB>Bearer …`, `'q'<TAB>KBearer …`,
  `(a)<TAB>Bearer …`, basecradle-router#502): **a value never ends between a scheme word and its
  token**, whatever stands before the tab. A backslash right before the tab is its word's last
  character, since the run crosses the tab. **The fleet's scheme word is any word ending in
  `bearer`, in any case, glued to anything before it** (basecradle-router#510; basecradle-harness
  `docs/telemetry.md` → Credential Scrubbing), read as written (`Bear'er'` is none). The print site
  and the `jq` fallback read every such word into the value with its token: nothing runs after
  them, so reading it there hands no boundary to another rule. One shape moved with it, stated
  (decided on basecradle-router#516, 2026-11-19): **a word that holds a credential name after a
  scheme word only #510 reads** is that scheme word's token, and a name inside it is its text, so
  the word after the token ships, where the reading before #510's ended the value at the scheme
  word, read the name as an assignment from inside the word and took the word after it
  (`A_TOKEN=abc-bearer 'B_TOKEN=x' eyJ… next=1` ships as `A_TOKEN='<a redacted value>' eyJ…
  next=1`, and `MY_API_KEY=}abc-bearer "DB_SECRET=-"a eyJ… b"` as `MY_API_KEY='<a redacted
  value>' eyJ… b"`). The word that ships is no credential's value under the fleet's reading, which
  the harness gave up reading so in 0.198.1, and the same shape after a plain `Bearer` shipped
  before. The box's credential rule reads only
  the two forms above, a stated limit below. Each copy reads it its own way, each at least as far as
  the print site where a regular expression can: the print site (`logfmt._value_end`) walks the
  words the run reaches; the box reaches the scheme word after any prefix of its closed pieces,
  none of which can stop inside a quote; and `wake-runner`'s `jq` fallback reads **lead words**
  (`logfmt._LEAD_WORD`: words whose every piece closes inside the run, built from one spelling,
  `logfmt.LEAD_OPENERS`), generated by `tests/fallback_rule.py` and held to it byte for byte. A
  quoted `'a<TAB>Bearer b'` is one word, so it opens no quote that could eat the fields after it. A word after a tab is reached unless it starts at a
  blank, a `,`, a `}` or a record break (a double-quoted one goes, as parity reads it). A value also
  goes on into the value of every **credential name it holds outside a quote**
  (`AUTH_TOKEN=x,DB_PASSWORD=<TAB>…`, `'q'DB_PASSWORD=Bearer …`; basecradle-router#504's review,
  from basecradle-harness#928): the redactor's next search starts past that name's `=`, so nothing
  else would read it. A name inside a quote is the quote's text, never an assignment. And a marker
  where the canary's run would end after it is the whole value, on the box and at the print site
  alike, so a value redacted twice stays one marker.
  The print site reads one value; the box reads a whole line, so **no piece ever crosses a bare
  `"`**, which on a JSON or logfmt line is the line's own (a request's `'` never takes the rest of an
  access line). Two passes:
  1. **Quote parity.** Whether a `"` opens a piece or closes the quoted value the assignment sits in
     (`a="X_TOKEN=" b=1`) is the count of quotes before it in the record, as every fleet consumer
     reads a line; a journal record is one record, so its quotes may span its lines. A name outside
     every quote whose word holds a double-quoted piece has the whole word as its value
     (`X_TOKEN="…"`, `X_TOKEN=abc"d e"`, `X_TOKEN=Y_TOKEN="…"`), scheme words before it included
     (`X_TOKEN=Bearer "…"`). Every other piece here must close: one left open could reach a later
     `"` and eat the fields between.
  2. **The run**, for every other value: a double-quoted value closed on its line before a word's
     end, whatever the parity, so a stray quote earlier (an inch mark, a traceback's `'"'`) never
     lets a quoted value through; then the word, its pieces allowed to stay open (each to its close
     or to a bare `"` or a record break).

  **A gap before a value is the value's** (basecradle-router#561), in a second reading beside the
  first, never in its place: a run of whitespace or control characters, line breaks included,
  after a name's `=`, an inner name's `=` or a scheme word is read past, and the value after it is
  taken with it, so the marker stands directly after the name
  (`A_TOKEN=<NEWLINE>value` ships as `A_TOKEN='<a value the box redacted>'`), the one place the
  NOC counts it. The gap is Unicode's whitespace and its `Cc` category, one set in every engine
  (`logfmt.VALUE_GAP_RANGES`). A word of prose after `NAME= ` is the accepted cost; a credential
  written in full is not. An inner name's gap is read only after pieces the run reads the same way
  open or closed (no bare `$` or `(`, no escaped `"`), since leftmost-first keeps the first reading
  that matches, not the longest, and a gap read after any piece let a shorter reading win.
  A marker after a gap is kept with its gap, as its source wrote it: only the box's own marker is
  written directly after the name, so the count of it stays what a source let through. One
  exception, as before #561: in the message, a record break right after the `=` gets the box's
  marker before it from the first reading, whatever follows the break. A gap reading after an
  empty assignment reads a credential name in the value as an inner name, so
  `A_TOKEN= B_TOKEN=x` ships as one marker after `A_TOKEN=`.
  **Why a second reading.** Read in place, a value past a gap consumed a later credential name or
  label whose own match took more, since leftmost-first keeps the first reading that matches, not
  the longest, and the box took less than it had: the NOC's differential found it in #562's block,
  and this repository's found sixteen more shapes. So every rule that anchors a value to a
  separator keeps its first reading byte for byte and gains a gap reading beside it: in the
  message, the union of the two readings' spans (the credential rule's two passes, `x-api-key`,
  `api[-_]?key=`, the bearer header's two readings and the JSON member, with the readings of the
  block that first read the gap, #562, so the message takes what either block before took). In
  every other field the credential rule's gap reading runs after the first, on what the first
  left, and only writes a marker over it, so that field takes at least what the first reading did.
  The first reading in every other field is the one before #562 with three changes, each leaving a
  value to the gap reading: no marker before a record break; none over a value of gap characters
  alone; and none over a value the gap reading reaches farther from the same `=` (a value the first
  reading cuts short before an inner name's gap, `A_TOKEN=aB_TOKEN= value`), unless the gap
  reading ends at a name's `=` whose value it has not read, since the pass after would take that
  name and leave its value. Only a field's first 64 values are read for it, so
  a field however long costs a bounded time; past them it is read as before this rule (a value the
  box has already written as its own, a quoted one, is never one of them). That check reads the gap
  reading within a window of 4,096 bytes (VRL counts bytes; the print site's is 4,096 characters, so
  on multi-byte text the box's reads less), which starts past the gap at the first
  reading's end however long it runs (basecradle-router#566, as the print site's has since #567), so
  a gap longer than the window never hides the value after it (`A_TOKEN=aB_TOKEN=`, 5,000 blanks,
  then the value).
  **The box writes its marker whole, or not at all** (basecradle-router#566). In every other field
  the gap reading runs on what the first reading left, and that text holds the first reading's own
  markers. A quote the gap reading opened before a name could close on a marker's opening `'` and
  end its span inside the marker, which then shipped cut (`DB_SECRET='<a value the box redacted>'
  value the box redacted>' …`), breaking the NOC's count of the box's marker, whose bytes are a
  contract (Part 5). So until a field is done, both readings write one character where the box's
  marker goes, U+FDD0, a noncharacter Unicode reserves for a program's own use. Every later reading
  reads that character as one whole piece of a word, as the message's pass never reads its own
  output. At the field's end each one left becomes the marker, and one a later reading took goes
  with that reading's span. A marker a source wrote is read as it always was. A field that already
  holds U+FDD0 is read with the marker itself, as before this change.
  An empty value (nothing but a gap to the record's end) is left as it is, except right before a
  record break: the canary's run crosses a break, so the marker stands between the `=` and the
  break, and nothing is taken.
  **The patterns are generated.** VRL composes no pattern from parts, so each host's file spells
  every piece out many times; `tests/credential_rule.py` writes each piece once, with what it reads
  (the fleet's scrub block, `tests/scrub_block.py`, carries the same two patterns for the message),
  writes the block into every host's file (`uv run python tests/credential_rule.py`), and the tests
  hold every host's block to it byte for byte. Change the rule there.
  **Where the box reads less than the print site, by design** (each named and pinned in
  `tests/test_vector_unit.py`): the close of the quoted value an assignment sits in, a `,` or `}`, a
  record break, and a single-quoted piece meeting a bare `"` all end a value; a substitution is read
  one level deep, with no quote tracked inside it; a bare `(` left open is an ordinary character;
  `\"` opens a JSON-escaped piece where a shell would read a literal quote; and a tab is part of a
  word, as it is of the canary's run, where the print site crosses one only after a lead word (so
  after a quoted value holding a blank, the box takes the word after the tab, and a double-quoted
  value glued after a tab goes with the word by parity). A
  bearer token is a value like any other, so a `,` or `}` inside one ends it too. One shape both
  over-read: an empty assignment closing a quoted value, followed by a field whose own value begins
  with a blank (`a="X_TOKEN=" b=" y"`), loses that field. The print site over-reads one more, which
  the box reads by parity: a name whose `=` closes a JSON string (`{"sig":"dGVzdKEY=","b":"x y"}`,
  base64 padding after a bare `KEY` since #504), where its shell reading opens a quote at the `"`.
  **The five limits stated on basecradle-router#510 are closed** (basecradle-router#516). Each came
  from rules running one after another, so a rule that read into another rule's text consumed that
  rule's label and left its value to no rule. Under the union each rule reads the line as it came:
  a value ending in any word the fleet reads as a scheme word loses the token after it, a value
  may open at a `,` or a `}` (a third reading of the run, for the message alone, which also reads a
  `${…}` piece), the assignment rule reads an `api_key=` inside an `x-api-key` header, an
  `api_key=` value opens at a quote escaped to any depth, and a piece left open before a scheme
  word is read both ways. `tests/test_vector_unit.py` (`_LIMIT`) pins each line with what the box
  ships now. One shape of the first stays, stated: a value whose token opens otherwise than a
  bearer token of the box's does (`=`, `(`, a tab) after a scheme word only #510 reads ships
  that token on the box (`A_TOKEN=abc-bearer =eyJ…`), since the credential rule reads a scheme word
  only as HTTP spells it and the bearer rule a token only from a token character, a quote, a
  substitution or an escape after blanks; the print site, and the harness on #514's reading since
  0.198.3, take it. Every field but the message is read by the credential rule alone, so there its
  own first two limits stand: a value ends at a scheme word it reads only as HTTP spells it, and
  never opens at a `,` or a `}`.
  **The credential rule's own two passes stay one rule.** Its run reads the parity pass's output,
  where each value the parity pass took stands as the box's marker (the marker and what is glued to
  it are read as one word), and the union carries that reading as it is: the run over the parity
  pass's output, its spans mapped back to the message. A merged span that holds a credential value
  and ends inside a word reads on once more, as a value whose first piece is the marker (the
  harness's `_past_marker`), whichever rule's span starts it (an `api_key=` gap reading on into a
  credential assignment, basecradle-router#561), as does every credential span at its own end.
  **Four properties hold by seeded fuzz in CI** (and over 30,000 lines each when this was
  written): the canary reads nothing the box ships; no credential-named assignment the rule leaves
  is followed by a value, by the rule's own reading of quotes; a quoted value closed before a word's
  end goes whatever junk came before it, which holds that reading to account; and, on every
  construct the two read alike, the box never leaves more of a fabricated secret than the print
  site does. The print site holds a fifth by its own fuzz: every bearer header the fleet's
  definition builds from words of closed pieces, in every credential-named context, loses its token
  (basecradle-router#510).
  **A standing differential holds the box and the print site to the harness**
  (basecradle-router#516). `tests/scrub_differential.py` reads every fuzzed text three ways: the
  box's `ai_scrub` on the boxes' Vector, the print site, and the harness's own scrub at the release
  the fleet runs (its published wheel, pinned by version and checksum and fetched in CI, never a
  locked dependency). Its generator is the union of every piece set the suite holds, the NOC's
  differential (basecradle-noc#1573), the shapes #510's three rounds found, and a credential-named
  JSON member inside none to six JSON strings. A secret the harness takes and the box or the print
  site leaves fails CI, unless a row of its table names the text's shape. Each row carries a
  predicate, a reason, where it is written down (a phrase this file holds, or #516 for a finding),
  and a fabricated example that must still differ, so a closed row fails
  until it is removed. Against the previous commit (on a pull request, the base branch's), any
  secret a host's old `ai_scrub` took and its new one leaves fails, with no table and no row; and
  so does any the old print site took and the new one leaves, unless a row states the shape (the
  one above). Run it deeper by hand:
  `uv run python tests/scrub_differential.py --seed 1 --lines 400000 --base main`, with
  `VECTOR_BIN`, `HARNESS_WHEEL` and `HARNESS_PYTHON` set (`--help`). Move its pin with the fleet's
  harness roll. `tests/scrub_compare.py` (standard library only) reads two configs over a server's
  own journal as counts
  (`journalctl -o json | python3 -I tests/scrub_compare.py counts OLD.yaml NEW.yaml`):
  records read, records the two write differently, records whose candidate output holds eight
  characters `main`'s redacted, and records whose message `main` leaves JSON and the candidate does
  not; `--where` adds each counted record's position, never its text.
- **The fleet's scrub is one block, copied by bytes** (basecradle-router#516). Pass 1 reads only
  `.message` and the parameter lines just above it, and leaves the scrubbed message in `msg`, so
  every host that runs it (these three, the NOC's `noc_scrub`, the web hosts' `web_scrub`) carries
  the same bytes between `THE FLEET'S SCRUB, PASS 1` and its end, which one sha256 holds
  (`tests/scrub_block.py` `BLOCK_SHA256`), plus its own parameters: `scrub_bearer_least` (the
  shortest bare bearer token taken; any length here, 8 on the web hosts), `scrub_vendor_keys` (the
  vendors' prefix rules beside the GitHub and BaseCradle ones), `scrub_heartbeat_to_quote` (a
  heartbeat URL ends at a `"`; `true` here and on the web hosts, whose request lines are JSON with
  a path a caller chose, Caddy's access lines on these three included, so a path that holds
  `/heartbeat/` never takes the rest of its line and the request's own fields with it, an escaped
  quote included, and one with a scheme is redacted from the scheme on even with nothing after
  `/heartbeat/`, so its userinfo never ships; `false`, for a host with no request lines, lets the
  run take the `"` and puts a kv value's closing quote back), `scrub_longest` (the longest
  message read, 1 MiB) and `scrub_most` (the most spans one message may hold, 1,024). A pattern is
  a literal in VRL, so the heartbeat parameter chooses between two statements in the block. **At
  `true` a secret glued to a heartbeat URL past its closing quote is no longer the URL's**
  (`url="…/heartbeat/K9"eyJ…`): the `\S` run took it with the quote, and now what is glued past
  the quote ships unless another rule reads it (decided on #516, 2026-11-19, for the request lines'
  sake). **A heartbeat URL whose slashes are JSON-escaped (`\/heartbeat\/`, as PHP's
  `json_encode` writes it) is read by neither value**, and its token ships; no writer in the fleet
  escapes a slash. Generated by `uv run python tests/scrub_block.py`; `tests/test_log_surface.py`
  holds every host's copy to it.
  **It fails closed:** no call in it can raise, and a pass that cannot vouch for its output (an
  offset that does not fit the text, a message past `scrub_longest`, more spans than
  `scrub_most`) ships `[REDACTED_A_LINE_THE_BOX_COULD_NOT_SCRUB]` in place of the message, never the
  message as it came, its identifier and writer check unchanged (`tests/test_scrub_block.py`
  forces each). It reads the message through one lossy reading first, each byte that is not UTF-8
  one U+FFFD as the box always shipped it, so every offset counts the bytes the rebuild cuts. The
  bounds keep the pass linear in the line: VRL copies the span object on every write, so their
  number is capped, and once the pass has failed no rule does more than scan; journald's own stream line is 48 KiB by default
  (`LineMax=`), so `scrub_longest` binds only a message a writer sends whole through the native
  protocol.
- **A credential-named JSON member loses its value** (decided by @origin on basecradle-router#516,
  2026-11-19), a rule of the block: a string value of a member named exactly `api_key`, `apikey`,
  `access_token`, `refresh_token`, `client_secret`, `password`, `secret` or `authorization`, in any
  case, with `-` or `_` or nothing between its words (never a bare `key` or `token`, and never a
  name that only holds one: `my_password` keeps its value). The name stays, and the value becomes
  the box's marker, `'<a value the box redacted>'`, to the JSON string's close, which stays, so the
  line stays JSON: `{"password":"…","n":1}` ships as `{"password":"'<a value the box
  redacted>'","n":1}`. The colon reads the gap on either side of it (whitespace or control
  characters, basecradle-router#561), so an escape or a NUL before the value's quote never leaves
  the value. The member's quotes may be escaped at any depth, its three at the same one:
  unescaped the value is read as JSON reads a string, and inside one to five JSON strings a quote
  behind a longer run of backslashes than the opener's is the value's own; at any other depth the
  value ends at its first quote. A value that is a marker already (the box's, the print site's, the
  harness's `[redacted]`) is left as it is. The message is read so; every other field, by the
  credential rule alone. No scrub in the fleet had this rule (a shapeless secret in a JSON member
  shipped everywhere); the harness has carried it since 0.198.4 (basecradle-harness#943), the same
  eight names, and the standing differential holds the box to it. The two read a value's end alike
  but in three shapes: deeper than five strings the box's value ends at its first quote, where the
  harness reads the close at any depth; a quote behind a shorter run than the opener's, the close
  of a string the member sits in and so a line no encoder wrote, ends the box's value, where the
  harness reads on to a quote its own run closes, into the field after it; and a raw control
  character, which no JSON string holds, ends the harness's value and not the box's.
- **A private key's armor goes whole, whatever names it** (basecradle-router#573), a rule of the
  block, to the fleet's one definition: basecradle-harness `docs/secret-shapes.md` →
  `private_key_armor` (v0.221.0, basecradle-harness#1039, for basecradle#934; read through JSON's
  escapes at v0.223.0, basecradle-harness#1053, basecradle-router#576). Before it no scrub in
  the fleet had the rule: a PEM body on a flattened journal line, its line breaks escaped, passed
  every rule unless a credential's name stood in front of it. An armor line is `-----BEGIN ` or
  `-----END `, a label ending in `PRIVATE KEY` or `PRIVATE KEY BLOCK`, and `-----`; a public key's
  and a certificate's armor are never taken. Three readings, on raw and escaped line breaks alike:
  **closed**, a BEGIN line to the first END line after it, whole, whatever stands between them,
  when it ends within 16,384 characters and no other BEGIN line comes first; **never closed**, the
  BEGIN line, up to eight header lines (`Proc-Type:`, `DEK-Info:`, `Comment:`, `Version:`, `Hash:`,
  `Charset:`, `MessageID:`, taken only when a body line follows them) and each following line of at
  least 16 base64 characters; **never opened**, the END line, the line beside it of any length (and
  beside an OpenPGP checksum, the line before it too) and each line of at least 16 before them, back
  no further than 16,384 characters. Each takes the escaped line breaks right after it, so inside a
  JSON string the marker stands before the closing quote. **Through JSON's escapes** (v0.223.0,
  #576; #573 found the two shapes the first release read short): a body character is a base64
  character or a `/` written escaped after any number of backslashes (`\/`, as PHP's `json_encode`
  writes every `/` by default), counted once, its backslashes with it; a separator is a gap
  character or `\n`, `\r`, `\t` or `\f` after any number of backslashes, never `\b`; both hold
  forward and back, so a key a PHP sender wrote and cut before its END line goes whole. A line read
  back never starts inside a JSON escape, right after a backslash or right after a `\u` and up to
  three hexadecimal digits, so the marker never leaves a lone backslash and the line stays JSON:
  `x\t`, `\u00e9`, `\b` and `\"` before a body are kept whole. Every run of backslashes is read
  alike, without parity, so after an escaped backslash (`\\MIIE…`) the body's first character is
  kept, the definition's stated cost. The check reads up to five characters before the reach, as
  context only, so a key read back to its full reach never splits an escape at its edge
  (`x\[REDACTED_PRIVATE_KEY]`, true of the first release). No field of the definition moved, so a
  comparison of its fields reads v0.223.0 as unchanged: the change is in the readings. The span
  ships as `[REDACTED_PRIVATE_KEY]`, or as the credential's marker, the name kept, where it starts
  where a credential-named value does (`PRIVATE_KEY="-----BEGIN …`). The definition's stated costs
  are the
  box's: prose that quotes a BEGIN and an END line loses what stands between them, a BEGIN line
  quoted alone loses itself and each run of 16 or more base64 characters after it, and a lone END
  line loses itself and the word before it. Not matched, as the definition states: an armor with
  four dashes, a URL-encoded one, a PEM encoded again as base64. The reach is in characters, as the
  definition's is, though VRL counts bytes: the closed reading counts the characters of the armor it
  found, and the reading back starts its window 16,384 characters before the END line. The patterns
  hold no lookaround and no backreference, so RE2 reads them as VRL does. Each BEGIN and END line
  is recorded before it is read, and past `scrub_most` of either the pass fails closed; each reading
  reads its text in windows of 4 KiB, then 64 KiB, then the rest, the next only while what the last
  holds could still be read on, so a reading costs about the armor's own length (the worst shape
  measured, a 1 MiB message of BEGIN lines whose header values hold the next, 1.7 s on Vector
  0.61.0, M1). `tests/armor_rule.py` states the definition twice, line by line in Python and as the
  box's patterns; `tests/test_armor_rule.py` holds the box to the Python reading byte for byte, on
  the standing differential's stream of armors and on the shapes at the readings' edges, and the
  Python reading matched the harness's own `_armor_spans` at v0.221.0 on 20,004 texts (#573) and at
  v0.223.0 (`ca91da6`) on 108,212 (#576), 31,918 of which v0.223.0 reads otherwise than v0.221.0.
- **Every field, because a writer chooses far more of the record than its message:** the identifier,
  the `CODE_*` fields, any field it names itself (journald's native protocol takes any upper-case
  name), and, by the binary it runs and the name it gives its process, `_EXE` and `_COMM`. The rule
  runs over every string in the event, a field sent more than once (a list) included, and a field whose
  own name is a credential's (`DEPLOY_API_KEY` sent as a journal field) ships the marker as its whole
  value (each of a list's), unless the value is empty or a marker already, so a source that sent its
  own redaction is never counted as a leak. A number or a timestamp cannot carry one. `_CMDLINE` is deleted outright (above).
- **It runs first**: after the `sudo`/Vector drops and the `_CMDLINE` deletion, before every
  token-shape rule and before the writer check. Before the shape rules, so each value is read as its
  writer wrote it and every credential-named assignment carries the one marker (after them,
  `X_API_KEY=…` shipped as `X_apiKey=[REDACTED]` and `AUTH_TOKEN=Bearer …` as `AUTH_TOKEN=Bearer
  [REDACTED]`, which nothing counts). Before the writer check, so a line marked `UNVERIFIED` is redacted
  exactly as an unmarked one.
- **A value the print site redacted passes untouched.** The print site's marker is `'<a redacted
  value>'`, a source doing its job, and the box leaves it, and its own marker, as they are wherever the
  canary's run would end after it, which is where both redactors end every value (anything glued to a
  marker is read as a value with it, and goes): the
  `api[-_]?key=` rule keeps both too (before #494 it read the print site's `'<a` as a value and shipped
  `ANTHROPIC_apiKey=[REDACTED] redacted value>'`). Both markers are one shell word with a space at
  their fourth character, so the canary reads `'<a` after the `=` and never matches.
- **The marker is the NOC's counter, and it is stable.** The NOC counts `'<a value the box redacted>'`
  per writer (identifier and host) as the signal that a source let a value through (basecradle-noc#1535).
  Its bytes are a contract: a change to them, here or in any host's file, is a change to the NOC's
  metric and moves only with it. It appears wherever the value stood: in `message`, and in any other
  field that carried one (a credential-named field is the marker alone). An identifier that carried
  one ships with the marker in `SYSLOG_IDENTIFIER` and in the `[identifier]` prefix alike, so read the
  writer from the field: that prefix then holds spaces, the NOC's record prefix (`[^] ]*`) does not
  read it as one, and no head on such a line is counted. It is never a fleet identifier, since none
  holds an `=`. The counted fields of a real
  line are lower-case names and never touched; `tests/vector/ai_credentials.yaml` pins real lines of
  the store's grammar, `cached_tokens=` and `cache_write_tokens=` among them, byte for byte.
- **Cost.** Measured on Vector 0.61.0 (M1, one thread, `stdin` → `ai_scrub` → `blackhole`, 200,000
  fabricated journald records of 28 fields, the box's measured average): 82,728 records/s before,
  35,927 after, about 16 µs more per record, nearly all of it VRL walking every field, not the
  patterns. A field with no `=` skips both passes, one with no `"` skips the parity pass (without
  that guard the parity pass alone took the rule to 16,345 records/s), and one pattern over the
  record's field names decides whether any name is a credential's before a second walk. An
  `ends_with` pre-check on each field name was slower than its one pattern (25,217).
  `ai.basecradle.com` journals about 179,000 records a day (2026-11-16), so the rule costs a few
  CPU-seconds a day there. The patterns are linear: `tests/test_vector_unit.py` runs them over
  200,000-character adversarial texts.

> **A merged change to this file is installed unattended, in the same tick that deploys it — but only
> over a config the NOC itself shipped** (basecradle-noc#677 / #680). The router's own `drift-check.sh`
> cannot see this file (it compares the *deploy stamp* against `origin/main`), so the whole path is the
> NOC's. Its `auto-converge` tick runs `deploy-router` on every `main` move (Part 3), which mirrors the new
> `vector.yaml` into the deployed tree without touching Vector, and **the same tick's Vector phase
> then runs the NOC's `deploy-vector` op** (basecradle-noc#202) to install it at `/etc/vector/vector.yaml`.
> The op installs from the *deployed* tree — never a fetch of its own, so it can apply only bytes
> `deploy-router`'s offline gate already vetted — validates the VRL before install, rolls back on failure,
> and reads the landing back. **A founder rule gates the unattended apply:** it runs only while the
> installed config is byte-identical to the previously deployed tree's copy (whose hash every
> `router-deploy` ledger row records), so there is nothing box-only for it to revert. Any other state — a box-only
> edit, an absent config, an unreadable box — **holds the apply** and stands as the NOC's
> `fleet-vector-config` `config_diverged` finding, withholding the *Fleet Drift Detection* ping until a
> human reconciles it. So a box-only edit is never durable on its own: it holds every later apply until
> the same change lands here. The hand `install` line below is the first install only.
>
> **No dollar sign in any comment in `vector.yaml`.** With interpolation on, as every box's unit runs it
> (the `20-env-interpolation.conf` drop-in below), Vector interpolates environment variables — both
> `${VAR}` and bare `$VAR` — across the whole file before it parses the YAML, comments included, so a
> dollar sign in a comment can fail the NOC's pre-install validation (verified on Vector 0.56, and on
> 0.61.0 with interpolation on: either form naming an unset variable, inside a comment, is
> `Missing environment variable in config`) and the apply is refused. The two sink `token:` values are the
> only dollar signs the file carries (on `ubuntu-1`, its owner destination's two besides, #442); write "dollar sign" in words anywhere else.

> **Division of labor (issue #116, basecradle-noc#202, basecradle-noc#677).** The router seat authors the
> version-controlled config here (this repo, merged to `main`). The **first install** below — the Vector
> package, the token file, the drop-in, the initial config — is a one-time on-box bootstrap by the
> **capital**, which also live-verifies it. Every later **update** of `vector.yaml` is the NOC's
> `deploy-vector` op, run unattended by the `auto-converge` tick under the rule above — never a hand
> install. It is not part of `deploy-router` itself, which deploys only the router daemon: the Vector apply
> is its own op, run in the same tick straight after it.

### First Install (Capital, On-Box, One-Time)

```bash
# one-time: install Vector from the official .deb — NOT Better Stack's setup-script.
# Why the .deb and not `curl …/setup-vector/ubuntu/<TOKEN> | sudo bash`: that URL carries the source
# token as a path segment, so it lands in argv (sudo/PAM and process logs capture it — the
# secrets-in-argv class the constitution prohibits), and the script auto-starts Vector on a generated
# config that embeds the token in every component id (Vector logs component ids constantly — the exact
# path that self-leaked the NOC token ~40×). The .deb carries no token and avoids both. The timber.io
# apt repo is dead (Vector moved to Datadog), so pin the release from GitHub.
VECTOR_VERSION=0.61.0
# checked against the release's own SHA256SUMS before it is installed — never an unverified package
cd /tmp && curl -fsSLO "https://github.com/vectordotdev/vector/releases/download/v${VECTOR_VERSION}/vector_${VECTOR_VERSION}-1_amd64.deb" \
  && curl -fsSLO "https://github.com/vectordotdev/vector/releases/download/v${VECTOR_VERSION}/vector-${VECTOR_VERSION}-SHA256SUMS" \
  && grep " vector_${VECTOR_VERSION}-1_amd64.deb\$" "vector-${VECTOR_VERSION}-SHA256SUMS" | sha256sum -c - \
  && sudo apt-get install -y "./vector_${VECTOR_VERSION}-1_amd64.deb" \
  && rm -f "vector_${VECTOR_VERSION}-1_amd64.deb" "vector-${VECTOR_VERSION}-SHA256SUMS" && cd -
# the .deb enables+starts Vector on its stock config — stop+disable until the scrubbed config is in place
sudo systemctl disable --now vector
# REQUIRED: without the journal group the journald source reads nothing, `vector validate` passes,
# health is green, and the stream is empty
sudo usermod -aG systemd-journal vector

# the token's only home (chmod 640 root:vector) — substitute the real token; never commit it.
# Pass it via stdin (this piped heredoc) or scp a pre-written file — never as a command argument.
sudo tee /etc/vector/betterstack.env >/dev/null <<'EOF'
BETTERSTACK_AI_SOURCE_TOKEN=<SOURCE_TOKEN>
EOF
sudo chown root:vector /etc/vector/betterstack.env && sudo chmod 640 /etc/vector/betterstack.env

# systemd drop-in so vector.service sees the token for ${…} interpolation (from the repo checkout)
sudo install -D -o root -g root -m 644 \
  deploy/systemd/vector.service.d/10-ai-betterstack-env.conf \
  /etc/systemd/system/vector.service.d/10-ai-betterstack-env.conf
sudo systemctl daemon-reload

# the interpolation drop-in (required from Vector 0.57): one fixed file, these exact bytes. Without
# it the config's ${…} placeholders load as their own literal text, `vector validate` still passes,
# and every request to the sinks is refused. The NOC's guards read it back by its bytes
# (`interpolation_dropin_missing`) and its `upgrade-vector` op writes the same file.
printf '[Service]\nEnvironment=VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true\n' \
  | sudo tee /etc/systemd/system/vector.service.d/20-env-interpolation.conf >/dev/null
sudo systemctl daemon-reload

# install the canonical scrubbed config (from the repo checkout), validate, then enable + start.
# First install only — every later vector.yaml update is the NOC's `deploy-vector` op, run unattended
# by its auto-converge tick, which installs from the deployed router tree, validates, rolls back on
# failure, and reads back.
# <fqdn> is this box's own: never another host's file, whose sinks name another source.
sudo install -o root -g vector -m 640 deploy/hosts/<fqdn>/vector.yaml /etc/vector/vector.yaml
# the writer map (#484): the config reads /etc/vector/fleet-writers.csv, and Vector cannot start
# without it. Its writer is the router's own, installed by the router's deploy (which comes first on a
# new box); bind it to Vector with the third drop-in, then build the map once before validating.
sudo install -D -o root -g root -m 644 \
  deploy/systemd/vector.service.d/30-fleet-writers.conf \
  /etc/systemd/system/vector.service.d/30-fleet-writers.conf
sudo systemctl daemon-reload && sudo systemctl start basecradle-router-writers.service
# validate with interpolation on, exactly as the unit will load it
sudo bash -c 'set -a; . /etc/vector/betterstack.env; VECTOR_DANGEROUSLY_ALLOW_ENV_VAR_INTERPOLATION=true vector validate /etc/vector/vector.yaml'
sudo systemctl enable --now vector
```

### Verify (the definition of done — capital)

In **Better Stack → Live Tail** for **the host's own** source (**"AI"** for `ai.basecradle.com`): (a)
system/journald logs flow, (b) the router's own daemon/unit logs flow, (c) host metrics populate the
**"Host (Vector)"** dashboard (source = the host's) — and **zero secret values** anywhere (the scrub is the gate). To test the scrub
offline, run the suites CI runs, `uv run pytest tests/test_vector_unit.py` with `VECTOR_BIN` pointing at
the pinned release: it runs `vector test` over every host's shipped file with only the writer map's
path redirected to a map built from a fabricated box (the real path exists only on a box), as the unit
runs it. For a one-off line, put the `ai_scrub` VRL in a file and run `vector vrl -i <event.json> -p scrub.vrl -o`,
with the writer check's block taken out (`vector vrl` has no enrichment tables, so its lookup does not
compile; `_without_the_writer_check` in that test does exactly this): a
synthetic `{"SYSLOG_IDENTIFIER":"sudo",…}` event must come back `aborted`, and a message carrying a
`ghs_…`/`…/heartbeat/…` token must come back `[REDACTED_…]`. Re-test after a reboot:
`systemctl status vector` active and Live Tail resumes.
