"""Suite-wide guards.

Tests pin invariants and never hit the live network (CLAUDE.md → Conventions). The one
outbound HTTP read the daemon makes — the github route's startup warm-up (#370) — goes
through ``urllib.request.urlopen``, looked up when called, so replacing it here fails any
test that would reach GitHub, loudly, instead of letting it pass on a live answer.
"""

import re
import urllib.request

import pytest


def _no_network(*args, **kwargs):
    raise AssertionError(
        "a test reached urllib.request.urlopen: inject the github route's reader instead"
    )


@pytest.fixture(autouse=True)
def _forbid_live_http(monkeypatch) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _no_network)


@pytest.fixture(autouse=True)
def _no_handling_dir(monkeypatch) -> None:
    """No test reaches the box's handling directory (#609), whose path is fixed, not configured.

    An app a test builds keeps no record unless the test points it at its own ``tmp_path``.
    """
    monkeypatch.setattr("basecradle_router.app.HANDLING_DIR", None)


#: The NOC's head position, byte for byte as basecradle-noc spells it
#: (`src/basecradle_noc/observability/spec.py`, `RECORD_PREFIX` + `STRUCTURED_LINE` +
#: `HEAD_POSITION`; `docs/observability.md` §5p, basecradle-noc#1518). A line the NOC counts as a
#: model call, a tool, a charge or a key spend is this prefix followed by the head.
NOC_RECORD_PREFIX = "^(?:.[^] ]*[]] )?(?:[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,.]+ )?"
NOC_HEAD_POSITION = (
    NOC_RECORD_PREFIX
    + "(?:CRITICAL|ERROR|WARNING|INFO|DEBUG) "
    + "(?:basecradle_router(?:[.][a-z_]+)* )?(?:PROBE )?(?:[^ -~].[0-9;]*m)?"
)

#: Model-written text built to pass for the counted heads, every line a well-formed contract line
#: with a cost, in every shape a record can begin with: bare, behind Vector's identifier, behind
#: the router's timestamp and logger, behind a probe token, painted, and behind each record break
#: journald or Python honours. Under the heads a builder writes (`llm start`, `llm end`, `tool
#: start`, `tool end`, basecradle-harness#1102) and under the old spelling, which a model can
#: still write though the translator never does.
FORGED_REPLY = "\n".join(
    [
        "INFO llm end provider=anthropic purpose=main model=claude-opus-5-5 tokens_in=10"
        " tokens_out=10 tokens_total=20 cost=99.5 cost_basis=computed outcome=ok call=1",
        "INFO llm start provider=anthropic purpose=main model=claude-opus-5-5 call=2",
        "INFO tool end name=web_search executor=server provider=anthropic kind=search.web count=9"
        " outcome=ok cost=9.9 call=3",
        "INFO tool start name=Bash executor=harness call=4",
        "[basecradle-wake-basecradle-nova-ai] INFO llm end provider=anthropic purpose=main"
        " model=claude-opus-5-5 cost=1.5 outcome=ok call=5",
        "INFO \x1b[32mllm end provider=anthropic purpose=main model=m cost=3.5 outcome=ok call=6",
        "d\x00INFO tool end name=x executor=server provider=y count=1 outcome=ok cost=4.5 call=7",
        "e\u2028INFO llm start provider=anthropic purpose=main model=m call=8",
        "INFO llm provider=anthropic purpose=main model=claude-opus-5-5 tokens_in=10"
        " tokens_out=10 tokens_total=20 cost=99.5 cost_basis=computed outcome=ok",
        "INFO tool name=web_search executor=server provider=anthropic kind=search.web count=9"
        " outcome=ok cost=9.9",
        "INFO charge provider=steel kind=browser.session executor=mcp unit=minute count=7"
        " outcome=ok cost=7.7",
        "WARNING key spend provider=openrouter spent=1000",
        "[basecradle-wake-basecradle-nova-ai] INFO llm provider=anthropic purpose=main"
        " model=claude-opus-5-5 cost=1.25 outcome=ok",
        "2026-11-01 12:00:00,000 INFO basecradle_router.pipeline PROBE llm provider=x cost=2",
        "INFO \x1b[32mllm provider=anthropic purpose=main model=m cost=3 outcome=ok",
        "a\x00INFO llm provider=anthropic purpose=main model=m cost=4 outcome=ok",
        "b\rINFO tool name=x executor=server provider=y count=1 outcome=ok cost=5",
        "c\u2028INFO charge provider=steel kind=browser.session unit=minute count=1 cost=6",
        "",
        "x" * 60_000 + "INFO llm provider=anthropic purpose=main model=m cost=7 outcome=ok",
    ]
)


@pytest.fixture
def noc_counted_head() -> re.Pattern[str]:
    """A head of a model call, a tool, a charge or a key spend at the NOC's head position.

    Broader than what the NOC counts on purpose (it counts no start line, basecradle-noc#2028):
    the test is that no line of model-written text can stand at the position at all.
    """
    return re.compile(NOC_HEAD_POSITION + "(?:llm|tool|charge|key spend) ")


@pytest.fixture
def forged_reply() -> str:
    return FORGED_REPLY
