# The Telemetry Contract

The log lines that more than one BaseCradle product writes or reads: how a line is shaped, what each field means, and what each color means. Every product keeps a byte-identical copy of this page and of `conformance.json` beside it, and proves its own writer against that file in CI.

**A line is on this page when two or more products use it.** A line only one product uses is in that product's own documentation. It still follows [The Line](#the-line) and [Fields](#fields), because every line lands in the same log.

**To add, move, change or remove anything, read [Keeping This Page True](#keeping-this-page-true) first.** The page changes before the code does.

## The Line

```text
INFO llm end provider=openrouter purpose=main model=z-ai/glm-5.2 duration=42.96s tokens_in=764942 tokens_out=236 tokens_total=765178 cost=0.0445 outcome=ok call=12 generation_id=gen-1791030923-8abbrsSEsIk06gI224Fi
```

1. **Severity,** then one space: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`.
2. **The head:** fixed words that name what happened (`llm end`). Never built from data.
3. **Fields:** `key=value`, one space apart.

A line of any other shape is **prose**: a sentence for a person, carrying no fields. A fact a chart needs is never only in prose.

**One line is one record, and its start is the writer's own words.** Readers recognize a head only at the start of a record, after the severity. Text from anywhere else (a tool's output, a vendor's error, a model's reply) is put inside a quoted value or behind a lead that no head can follow, so it can never pass for a line of this contract.

### Values

Every product renders a value to the same bytes, in this order:

1. **Flatten.** Each control character (Unicode category `Cc`) becomes a space, every run of whitespace becomes one space, and both ends are trimmed. Whitespace is Unicode whitespace, as Python's `str.split()` reads it.
2. **Bound,** for text the writer did not write itself: at most 240 characters, the closing `…` included. The cut never falls inside a run of `[A-Za-z0-9_-]`: it backs up to the start of the run. A value that is one such run longer than the bound is omitted.
3. **Quote** a value that holds a space, an `=` or a `"`: wrap it in `"` and turn each `"` inside it into `'`. Nothing is escaped, and a backslash is an ordinary character.

- **A field with nothing to say is left out.** Never an empty value, never a placeholder, never a zero the source did not state. `0` is written when it is a fact.
- **Booleans** are `true` and `false`.
- **Lengths of time** are seconds with a trailing `s` (`3.41s`). **Moments** are ISO 8601 in UTC (`2026-11-01T03:12:40Z`).
- **Money** is US dollars in plain decimals, never scientific notation, never negative.
- **`kind`, `outcome` and `reason`** are slugs: lowercase `[a-z0-9_.:-]`.
- `unspoken`'s `text` is the one value that is always quoted and never bounded, because that line is the only place the text exists.

### Order

Read a field by its name, never by its position. Four positions are fixed, because readers match on them:

- `provider` is first on `llm start`, `llm end` and `key spend`.
- `name` is first on `tool start` and `tool end`.
- `unspoken` opens with `timeline`, `kind`, `chars`, in that order.
- `billing`, when present, is last on `llm end`.

## Fields

**A field name means one thing on every line of every product,** including lines that are not on this page. Three fields take their vocabulary from the head they sit on, and their meaning stays the same: `kind` (which sort of the thing), `outcome` (how it ended) and `reason` (why, as a slug, never a sentence).

A line may carry extra fields of its writer's own. They are listed in that product's documentation, and no other product reads them.

| Field | Meaning |
|---|---|
| `provider` | The vendor that bills the work, or the memory software that did it. |
| `model` | The vendor's model id, exactly as it was configured. |
| `timeline` | The uuid of the BaseCradle timeline the work is for. |
| `delivery` | The router's id for the delivery that started the wake. Absent when no router started it. |
| `agent` | The agent's slug. |
| `source` | Where the traffic came from: the router's route for it (`github`, `basecradle`), `probe` for the fleet's own test traffic, which calls no model, or `health_check` for a real model call made to prove an agent still works. See [Probes](#probes) and [Health Checks](#health-checks). |
| `item` | The uuid of the message or task being worked. |
| `handle` | The platform handle of the item's author. |
| `call` | The writer's id for one model call or one tool use. See [Starts and Ends](#starts-and-ends). |
| `generation_id` | The vendor's id for the model call. On a tool's line, the model call the tool ran inside. |
| `step` | Where in the agent's turn the work happened, as `n/max`. |
| `attempt` | Which try at the line's own unit of work this is, as `n/total`. |
| `attempts` | How many tries the line's own unit of work took: a number, never a list. Tries made by someone else carry their own name (`routing_attempt`, `routing_attempts`). |
| `executor` | Who ran the work: `harness` (the agent's own runtime), `mcp`, or `server` (the vendor, inside a model call). |
| `duration` | Wall time of the unit the head names. |
| `count` | How many of the head's subject the line accounts for. |
| `chars` | A length in characters, never bytes. |
| `cost` | US dollars for the unit at the vendor's rate. A free credit or a discount on the vendor's bill is never taken off. |
| `cost_basis` | `computed` when the writer worked `cost` out from published rates. Absent when the vendor stated it. |
| `cost_gap` | Why billed work carries no `cost`. The words are on [`cost unpriced`](#cost-unpriced). |
| `error` | Someone else's error text, bounded. |
| `detail` | A sentence explaining `reason`, bounded. |
| `signal` | The signal that stopped the work, without `SIG`: `TERM`. |

### Provider Names

`provider` is a lowercase slug, `[a-z0-9._-]+`. A person reads it by this table, which never appears on a line. A slug with no row reads as itself.

| Slug | Name |
|---|---|
| `anthropic` | Anthropic |
| `brave` | Brave |
| `exa` | Exa |
| `google` | Google |
| `mempalace` | MemPalace |
| `mempalace-previous` | MemPalace Previous |
| `openai` | OpenAI |
| `openrouter` | OpenRouter |
| `perplexity` | Perplexity |
| `refuseless` | Refuseless |
| `steel` | Steel |
| `wiro` | Wiro |
| `x` | X |
| `xai` | xAI |

A tool's `name` is `[A-Za-z0-9_-]{1,64}`. An MCP server's tool is `<server>__<tool>`. When a model calls a tool that does not exist, `name` is whatever the model wrote.

## Starts and Ends

A model call and a tool use each write two lines: a **start** as the work goes out, and an **end** when it is over. Both carry the same `call`, a short number that is unique within the wake.

- **Every start gets an end.** A start with no end means the work is running now, or the wake was killed.
- **Each try is its own pair.** A retried call is a start, an end with `outcome=retrying`, then a new start with a new `call`.
- **An end may stand alone,** with a `call` of its own, when the writer never saw the work begin: a tool the vendor ran inside a model call, a call refused before it ran, a subagent's call read afterwards.
- **One try may have a second end.** When the vendor billed an answer that could not be used, the first end says so (`fallback`) and the second says what was done about it (`retrying` or `failed`). A reader pairing lines takes the first.
- **Count ends, never starts.**
- **A start never says what the work was asked to do:** no command, URL, query, prompt or message.

A Claude Code builder's next start is written right after the `retrying` end, because its stream does not say when the next try goes out.

## Model Calls

### `llm start`

`provider`, `purpose`, `kind`, `model`, `timeline`, `delivery`, `step`, `call`, each as on `llm end`.

### `llm end`

| Field | Meaning |
|---|---|
| `provider` | The vendor that bills the call. |
| `purpose` | `main` (the agent's own turn), `memory` (a call the memory system makes) or `helper` (a second model working for the agent). |
| `kind` | The job within `purpose`: `rerank`, `image.describe`, `video.describe`, `search.grounding`. Absent on `main`. |
| `endpoint` | The company that served the call, when `provider` is a router of models. |
| `residency` | Where the call ran, as the vendor reports it or the request pinned it. `global` means the vendor chose. |
| `model`, `timeline`, `delivery`, `step`, `call`, `generation_id` | As in [Fields](#fields). |
| `duration` | The caller's whole wait, retries included. Absent on `retrying`, and where the writer cannot know it. |
| `tokens_in` | Every input token billed, cached ones included. |
| `tokens_out` | Every output token billed, reasoning included. |
| `tokens_total` | `tokens_in` plus `tokens_out`. |
| `cached_tokens` | The part of `tokens_in` read from the vendor's cache. |
| `cache_write_tokens` | The part of `tokens_in` written to it. |
| `tokens_reasoning` | The vendor's own count of reasoning tokens. It can exceed `tokens_out`; never correct it. |
| `cost`, `cost_basis`, `cost_gap` | The price of the call's tokens. A tool's fee goes on the tool's line. |
| `billing` | `byok` when the cost lands on our own vendor invoice, not the router's credits. |
| `outcome` | See [Outcomes](#outcomes). |
| `reason` | A [fault slug](#fault-slugs) on `retrying` and `failed`. On `fallback`: `truncated`, `empty_response`, `missing_parts`, `parse` or `invalid_response`. |
| `category` | The vendor's own word for a refusal. |
| `detail` | As in [Fields](#fields). |
| `attempt` | As in [Fields](#fields), on `retrying` and `failed`. |
| `next_in` | The wait before the next try, on `retrying`. |

#### Outcomes

| Outcome | What Happened | Billed |
|---|---|---|
| `ok` | The answer was used. | Yes |
| `refused` | The vendor refused the content. Never retried. | Yes |
| `fallback` | The vendor answered and billed, and the answer could not be used. | Yes |
| `retrying` | No usable answer. Another try follows. | No |
| `failed` | No usable answer. No other try follows. | No |

`retrying` and `failed` never carry tokens or cost. **A call, for counting, timing or pricing, is an `llm end` whose outcome is neither of those two.**

**Severity:** `ok` is `INFO`, everything else is `WARNING`, and `failed` is `ERROR` only when nothing will try again and a person has to act: an agent's own call given up after its retries, or a helper model that is set up wrong (once per wake).

#### Fault Slugs

| What Was Seen | `reason` |
|---|---|
| No HTTP answer: the connection failed or broke | `transport` |
| `401`, `403` | `config:auth` |
| `402` | `config:billing` |
| `404` | `config:model_not_found` |
| `413` | `payload_too_large` |
| `429` | `rate_limited` |
| `504`, or the writer's own deadline ran out | `timeout` |
| Any other `5xx` | `server_error` |
| Any other status | `api_error` |

A writer that knows more names the closer cause: `context_length`, `truncated`, `invalid_response`, `tool_schema`, `undecodable_video`, `provider_error`, `internal`, `stopped`, or another `config:<cause>` for a fault only a person can fix.

## Tools

### `tool start`

`name`, `executor`, `timeline`, `delivery`, `step`, `call`, each as on `tool end`.

### `tool end`

**One line for each tool use, whoever ran it.** A tool the vendor runs inside a model call gets one line per model call, with its uses in `count`.

| Field | Meaning |
|---|---|
| `name` | The tool, as the agent knows it. |
| `executor`, `model`, `timeline`, `delivery`, `step`, `call`, `generation_id` | As in [Fields](#fields). |
| `provider` | The vendor that did or billed the work. Absent when there is none. |
| `kind` | The sort of metered work: `image.generate`, `image.edit`, `video.generate`, `audio.transcribe`, `search.web`, `search.grounding`. |
| `count` | Uses. Always present when `executor=server`. |
| `duration` | Absent when `executor=server`: the model call already timed it. |
| `outcome` | See [Tool Outcomes](#tool-outcomes). |
| `status` | What the far end answered: an HTTP status, or `nxdomain`. |
| `cut_at` | The length the result was cut to before the model saw it. |
| `reason` | Why it was not `ok`. |
| `error` | The failure's own text. The line is then `WARNING`. |
| `target` | What a platform tool was asked for, as `<kind>:<identifier>`, on a failure. |
| `cost`, `cost_basis`, `cost_gap` | The tool's own fee, never model tokens. |

`reason` is one of: `unknown_tool`, `withheld`, `server_side`, `elision_marker`, `invalid_arguments`, `repeated_refusal`, `publish_refused`, `exception`, `tool_error`, `memory_error`, `platform_error`, `fetch_failed`, `refused`, `stopped`, a [fault slug](#fault-slugs), or, for a tool the vendor ran, the vendor's own code in lowercase.

#### Tool Outcomes

| Outcome | What It Means | `reason` |
|---|---|---|
| `ok` | The work was done, even if the news is bad: a `404`, a command that exited nonzero, a result cut at its limit. | Absent |
| `degraded` | Done and usable, with a shortfall. | Required |
| `error` | Not done, or not usable. | Required |

The verdict comes from the tool, never from reading its text. A Claude Code builder's stream marks a command that exited nonzero as an error and gives no exit code, so its line is `outcome=error reason=tool_error`.

#### A Fee the Tool's Server States

A tool that runs in an MCP server can cost money its caller cannot see. The server, or a program in front of it, states the fee in the result of the call: in the result's `_meta`, under the key `com.basecradle/fee`, as an object with these keys.

| Key | Meaning |
|---|---|
| `cost` | US dollars for this one call at the vendor's rate, as a number. `0` when the vendor has no charge for that kind of call. |
| `cost_basis` | `computed`, or absent when the vendor stated the figure. |
| `cost_gap` | Why the call was billed and has no `cost`, in the words of [`cost unpriced`](#cost-unpriced). Never beside `cost`. |
| `provider` | The vendor that billed. |
| `kind`, `count` | As on `tool end`, when they apply. |

- The caller copies each key onto the `tool end` it already writes for that call, and writes `cost unpriced` for a gap as for any other. It adds nothing of its own and writes no second line.
- A result with no such key is a tool with no fee.
- A dollar that belongs to one call goes here. Work billed by quantity across calls (minutes of a session) is not one call's fee and is never stated this way.

### `cost unpriced`

**A real charge nobody can price.** One `WARNING` per wake for each gap. Every call or use it covers also carries the reason as `cost_gap`, which is the count.

| Field | Meaning |
|---|---|
| `provider`, `model`, `timeline`, `delivery` | As in [Fields](#fields). |
| `charge` | What has no price: `tokens`, `grounding`, `search`, `image`, `audio`, `container_time`. |
| `reason` | `unknown_model` (no price for the model), `unpriced_tier` (a price, but not for this tier), `unpriced_host` (a host the price does not cover), `rates_unavailable` (a live price list could not be read), `not_reported` (the vendor left out a figure the price needs). |

## The Wake

The BaseCradle Harness writes these for its agents. A Claude Code builder has none: the router's own lines are its record.

| Line | When | Fields |
|---|---|---|
| `wake start` | The wake begins. | `timeline`, `delivery`, `trigger`, `provider`, `model`, `mcp_servers` |
| `wake end` | The wake is over, however it ended. | `timeline`, `delivery`, `outcome`, `error`, `signal`, `turns`, `steps`, `posted`, `duration` |
| `wake deferred` | An item waits for a later wake. | `timeline`, `item`, `kind`, `reason` |
| `wake stalled` | An item is given up after its tries. | `timeline`, `item`, `kind`, `handle`, `resumes`, `tool_calls`, `note`, `reason`, `detail` |
| `wake reported_failure` | A failure was told to the timeline. | `timeline`, `delivery`, `kind` (`permanent`, `billing`, `outage`), `reason`, `provider`, `item` |
| `wake billing_blocked` | A later wake is blocked by the same empty account. | `timeline`, `delivery`, `reason`, `provider` |
| `Wake breaker TRIPPED` | Too many wakes on one timeline, too fast. | `timeline`, `count`, `threshold`, `window`, `cooldown`, `hold` |

`wake end`'s `outcome` is `ok`, `error`, `deferred` (the router will run this wake again) or `stopped` (someone stopped it). **Whether a wake failed is the router's word, never the BaseCradle Harness's:** only the router knows whether another try follows.

### `unspoken`

What the agent wrote that reached no timeline: `timeline`, `kind` (`narration`, `reserve` or `stuck`), `chars`, `text`.

### `memory recall`

What a memory search put in front of the model: `provider`, `surface` (`turn0` or `tool`), `rerank` (`on` or `off`), `pool`, `fetched`, `injected`, `duration`, `chars`.

### `key spend`

What a vendor says the agent's own key has been billed, once per wake.

| Field | Meaning |
|---|---|
| `provider`, `timeline`, `delivery` | As in [Fields](#fields). |
| `outcome` | `ok` or `error`. |
| `spent` | US dollars, **cumulative**. Never named `cost`, which readers add up. |
| `since` | When the vendor's counter started. |
| `as_of` | When the vendor read it. |
| `reason` | A fault slug, `not_reported` or `exception`. |

### `palace scrub` and `palace prune`

The result line of two maintenance commands the NOC runs and reads. A run that could not finish writes `palace scrub failed` or `palace prune failed`, with `error`. The others carry `palace`, `mode`, and one count for each thing done; the BaseCradle Harness's own documentation lists them.

## The Router

The router's lines carry the time and the logger's name around the severity, and their head is a field:

```text
2026-11-02 03:00:12,418 INFO basecradle_router.pipeline stage=wake outcome=ok delivery=0192f3a4-5d6e-7f80-9a1b-2c3d4e5f6a7b agent=nova source=github attempt=1/4 exit=0 duration=23.1s
```

| Line | What It Says |
|---|---|
| `stage=<stage> outcome=<outcome>` | One step of one delivery: `route`, `verify`, `normalize`, `resolve`, `lock`, `dedup`, `coalesce`, `recheck`, `wake_lock`, `breaker`, `wake`. |
| `event=wake_start`, `event=wake_end` | The start and the close of one try at a wake, for a person reading along. |
| `event=breaker_tripped` | Too many wakes, too fast. `ERROR`. |
| `RECOVERY FAILED` | A server did not come back healthy after a reboot. Prose, written once by the check the router runs after the reboot, under that check's own name in the journal. |
| `UNVERIFIED uid=<n>` | A line whose writer is not an account the router lists for the name it wrote under. The router's log forwarding puts this mark where the severity would be, with the writer's uid, and puts `unverified-` in front of the name. The line counts as nobody's: no reader that counts an agent's or the router's lines counts it. |

- **`stage=wake` is the fleet's record of a wake.** Its `outcome` is `ok`, `failed`, `deferred` (another try is scheduled) or `stopped`. Wake time and wake failures are read from this line and no other.
- Elsewhere `outcome` may also be `ignored` or `rejected`.
- **A line about a delivery for a timeline carries `timeline`.** A delivery from GitHub is for none, and its lines have none.
- `via` names the route a probe came in on, beside `source=probe`.
- Its other `event=` lines are in the router's own documentation.

## Probes

A line the fleet writes to test its own readers. The code that writes the real line writes it too, so a change to one changes the other.

- The word `PROBE` stands right before the head.
- It is always `INFO`, whatever the real line's severity.
- It carries `source=probe`, and a `provider` on it is a made-up name.

**A reader that counts or adds up leaves out `source=probe`.**

## Health Checks

A real model call, on an agent's own key, made to prove the agent still works: after an upgrade, after a change of model, or by hand. The agent was doing no work.

- Every line of the check carries `source=health_check`, and none carries `timeline`.
- The numbers are real and the money was spent, so **a reader that adds up an agent's spend counts it.** A reader that adds up the spend of timelines leaves it out.
- A wake on a real timeline is never one, even when its message was sent as a test.

## Spend and Timelines

**A line that carries `cost` carries `timeline`.** Two kinds do not: a builder's, because its work comes from GitHub, and a health check's.

## Colors

Four colors, with one meaning each in every product's log.

| Tier | Color | Code | Means |
|---|---|---|---|
| Success | Green | `\x1b[32m` | Began, ended well, or recovered. |
| Bookend | Blue | `\x1b[34m` | A wake closed. Its `outcome` says how. |
| Warning | Yellow | `\x1b[33m` | Not as asked, and not a failure: skipped, deferred, blocked, retried. |
| Operator's Choice | Yellow | `\x1b[33m` | Someone chose it, such as stopping a wake. Never red. |
| Failure | Red | `\x1b[31m` | Failed. |

- A color wraps a whole head or a whole `key=value`, never part of one, and is followed by `\x1b[0m`.
- It is added after values are rendered, so no value can carry one.
- `outcome`: `ok` is green; `degraded`, `retrying`, `refused`, `fallback`, `deferred` and `stopped` are yellow; `error`, `failed` and `rejected` are red. A word not listed is plain.
- The heads `llm start`, `llm end`, `tool start`, `tool end`, `unspoken` and `key spend` are always plain, because readers match on them.

## Secrets

Nothing on this page hides a value. A line is redacted once, where it leaves the server.

## Who Uses Each Line

This table decides what is on the page. **A product writes a line** when its code produces it. **A product reads a line** when its code matches it: a chart's data, an alert, a check, a command that reads another's output. A person reading the log is not a reader.

The products are the **BaseCradle Harness** (`basecradle-harness`), the **router** (`basecradle-router`), the **NOC** (`basecradle-noc`) and the **capital** (`basecradle`, whose own scripts read some of these lines).

| Line | Written By | Read By |
|---|---|---|
| `llm start` | BaseCradle Harness, router | |
| `llm end` | BaseCradle Harness, router | NOC |
| `tool start` | BaseCradle Harness, router | |
| `tool end` | BaseCradle Harness, router | NOC |
| `cost unpriced` | BaseCradle Harness, router | |
| `wake start` | BaseCradle Harness | capital |
| `wake end` | BaseCradle Harness | NOC, capital |
| `wake deferred` | BaseCradle Harness | NOC |
| `wake stalled` | BaseCradle Harness | NOC |
| `wake reported_failure` | BaseCradle Harness | NOC |
| `wake billing_blocked` | BaseCradle Harness | NOC |
| `Wake breaker TRIPPED` | BaseCradle Harness | NOC |
| `unspoken` | BaseCradle Harness | NOC |
| `memory recall` | BaseCradle Harness | NOC |
| `key spend` | BaseCradle Harness | NOC |
| `palace scrub` | BaseCradle Harness | NOC |
| `palace prune` | BaseCradle Harness | NOC |
| `stage=` | router | NOC |
| `event=wake_start` | router | |
| `event=wake_end` | router | NOC |
| `event=breaker_tripped` | router | NOC |
| `RECOVERY FAILED` | router | NOC |
| `UNVERIFIED uid=<n>` | router | NOC |

## Keeping This Page True

### Where Something Belongs

1. **Two or more products use it: it is on this page.** One product uses it: it is in that product's documentation. Count products, not times used.
2. **The same rule holds for a field and for a word** (a new `reason`, `kind` or `outcome`), not only for a whole line. [Fields](#fields) is the common vocabulary: a product that needs one of those things uses that name, on its own lines too.
3. **A start and its end stay together.** If either one is shared, both are on the page.
4. **Use is code, not traffic.** A line nobody has written this month is still shared while the code to write it and the code to read it exist.
5. **It is in one place, never two.** Moving it means taking it out of where it was, in the same job.

### What to Do

| What Happened | What to Do |
|---|---|
| **Added** | |
| One product needs a new line | It goes in that product's documentation. Check here first that the line's name is not taken and that its fields mean what they mean here. |
| A new line will have two users from the start | It goes on this page before anyone writes it. |
| A shared line needs a new field or word | It goes on this page first if another product will read it or write it. If not, it goes in the writer's documentation. |
| A new vendor | Add its row to [Provider Names](#provider-names). |
| A vendor reports something no field here can hold | Stop and ask. It is a question about the page, for every product at once. Never invent a field for one vendor. |
| A new product, or a new runtime for agents | It takes a copy of the page and the checks below, and its name goes in the table above for every line it uses. |
| **Moved Onto the Page** | |
| A second product starts writing or reading one product's line | Move the line here, then build the second use. It keeps its name. |
| A chart, alert or check is wanted on a product's own line | The same: that is a second product reading it. |
| Two products turn out to have their own line with one name | If it is the same thing, it is shared: move it here. If not, one of them is renamed. |
| **Moved Off the Page** | |
| One of two products stops using a line | Take its name out of the table. If one product is left, move the line to that product's documentation. It keeps its name. |
| A product is retired | The same, for every line that names it. |
| A shared line's job passes from one product to another | Change the table. The line stays, with the same name and meaning. |
| **Changed** | |
| A name is wrong, or a meaning has to change | Make a new name. A name never changes its meaning. |
| A format rule changes (values, order, colors) | Change the page and `conformance.json` together, then every writer. |
| Only the wording of this page changes | Change the page and every copy. No code moves. |
| A program does not do what this page says | The program is wrong. Fix the program. If the page is the thing that is wrong, change the page first. |
| **Removed** | |
| Nobody needs a line any more | Take out the readers, then the writers, then its place on the page. |
| A name was used once and dropped | Never use it again for something else. Old logs still hold it. |

### The Order of Work

| Job | 1 | 2 | 3 | 4 |
|---|---|---|---|---|
| Add, or move onto the page | The page | The writers | The readers | |
| Rename, or replace | The page names both, and says which is leaving | The readers accept both | The writers switch | The old one comes out of the readers, then the page |
| Remove, or move off the page | The readers stop | The writers stop, if the line is going away | The page | |

- **A step begins when the one before it is live on every server,** not when it is merged.
- **The old form stays readable while any reader still looks back at a day that holds it.** A report that re-reads yesterday needs yesterday's form.

### Who Decides

- The capital decides what is on the page, and is the only one to change it. A product that needs a change asks, before it writes code.
- `@origin` names anything a person will read on a chart, and anything that tells real traffic from test traffic.
- The page, `conformance.json` and every copy change in one job. A change with a copy left behind is not finished.

### The Checks That Catch It

A person will forget this page. These do not.

| Check | Where It Runs | What It Catches |
|---|---|---|
| Every shared line I write names me as a writer, and every row that names me as a writer is a line I still write | Each product's CI | A line that became shared, or stopped being |
| The same, for the lines I read | Each product's CI | A new chart on a private line, or a reader that is gone |
| Every line only I use is in my documentation, and takes no name from this page | Each product's CI | An undocumented line, or a clash |
| My writer produces the exact bytes in `conformance.json` | Each product's CI | A drifting format |
| Every row has two products, or is half of a pair that does | The capital's CI | A line that should move off the page |
| Every copy matches the capital's | The NOC, all day | A copy left behind |
