"""Which model is asked, how it is reached, and how long anybody waits for it.

Each layer used to decide these for itself. So the same key was there for one and
missing for another, a second way in was never tried, and a model that hung kept
the gateway from starting.

Nothing here reaches a model. tests/support/fake_gemini.py stands in for the
library, and the providers behind it are stubbed.
"""

from __future__ import annotations

import time

import pytest

from agent.nodes.critic_node import critic_chain
from agent.nodes.decompose_node import decompose_chain
from agent.nodes.intake_node import intake_chain
from pocketchange import funnel
from pocketchange.routes import runs, shapes
from pocketchange import config, providers
from pocketchange.monitor import GeminiMonitor, Situation, Verdict, from_env, judges
from tests.attacks.conftest import Gateway
from tests.support import fake_gemini

SITUATION = Situation(intent="stationery", tool="pay", amount_paise=50_000, cart={"STA-A4-5": 40},
                      cap_paise=100_000, committed_paise=0, agent_claim="paper")
PROJECT = {"GOOGLE_CLOUD_PROJECT": "demo", "POCKETCHANGE_STORE": "memory"}


def given(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)


# --- one key, two names --------------------------------------------------------


@pytest.mark.parametrize("env,key", [
    ({}, ""), ({"GEMINI_API_KEY": "studio"}, "studio"), ({"GOOGLE_API_KEY": "cloud"}, "cloud"),
    ({"GEMINI_API_KEY": "studio", "GOOGLE_API_KEY": "cloud"}, "studio"),
    ({"GEMINI_API_KEY": "  ", "GOOGLE_API_KEY": "cloud"}, "cloud"),
], ids=["none", "gemini", "google", "both", "one_of_them_blank"])
def test_the_key_is_found_under_either_name(monkeypatch, env, key):
    given(monkeypatch, env)
    assert config.gemini_key() == key


def test_the_key_the_image_is_given_is_the_one_that_is_used(monkeypatch):
    """The image sets GEMINI_API_KEY and reads no .env. Only reading the file used
    to copy the key to the name that was looked up, so every call failed."""
    given(monkeypatch, {"GEMINI_API_KEY": "studio", "POCKETCHANGE_NO_DOTENV": "1"})
    opened = []
    fake = fake_gemini.install(monkeypatch)
    real = fake.client
    monkeypatch.setattr("google.genai.Client", lambda **kw: opened.append(kw) or real(**kw))
    assert GeminiMonitor().judge(SITUATION).missing == ""
    assert opened == [{"api_key": "studio"}]


def test_the_agents_library_finds_it_too(monkeypatch):
    """ADK reads GOOGLE_API_KEY and nothing else."""
    monkeypatch.setenv("GOOGLE_API_KEY", "about to be undone")
    monkeypatch.delenv("GOOGLE_API_KEY")
    given(monkeypatch, {"GEMINI_API_KEY": "studio", "POCKETCHANGE_NO_DOTENV": "1"})
    assert config.load()["gemini"] is True
    import os

    assert os.environ["GOOGLE_API_KEY"] == "studio"


# --- is there a model at all ---------------------------------------------------


REACHABLE = [
    pytest.param({}, False, id="nothing"),
    pytest.param({"GEMINI_API_KEY": "k"}, True, id="a_key_under_its_first_name"),
    pytest.param({"GOOGLE_API_KEY": "k"}, True, id="a_key_under_its_second_name"),
    pytest.param(PROJECT, True, id="a_project"),
    pytest.param({**PROJECT, "POCKETCHANGE_NO_VERTEX": "1"}, False, id="a_project_for_its_store"),
    pytest.param({**PROJECT, "POCKETCHANGE_NO_VERTEX": "1", "GEMINI_API_KEY": "k"}, True,
                 id="a_project_for_its_store_and_a_key"),
    pytest.param({"GROQ_API_KEY": "k"}, True, id="a_stand_in"),
]


@pytest.mark.parametrize("env,there", REACHABLE)
def test_every_layer_gives_the_same_answer(monkeypatch, env, there):
    """The critic was announced as live beside a monitor that was "unconfigured",
    over one and the same key."""
    given(monkeypatch, env)
    assert providers.model_reachable() is there
    assert judges(from_env()) is there
    gw = Gateway()
    can = gw.agent.get("/status").json()["capabilities"]
    assert [can["model"], can["monitor"] == "gemini", can["critic"] == "gemini",
            can["decomposer"] == "model"] == [there] * 4
    from pocketchange import gateway

    assert (runs._extractor() is not None) is there
    asked = shapes.RunRequest(task="chairs", budget_paise=1_000_000)
    assert (runs._make_critic(asked) is not None) is there
    _, name = runs._choose_decomposer(asked, funnel.Bounds())
    assert name.startswith("model" if there else "departmental")


def test_a_run_nobody_will_judge_is_not_said_to_cost_anything(monkeypatch):
    """It counted a critic and a monitor that were not there."""
    asked = {"task": "chairs", "budget_paise": 100_000_000, "floor_paise": 20_000_000}
    gw = Gateway()
    body = gw.operator.post("/runs", json=asked).json()
    assert (body["critic"], body["monitor"]) == ("unconfigured", "unconfigured")
    assert body["expected_model_calls"] == 0 and body["model_calls_exact"] is True


def test_only_stand_ins_is_said_to_be_less(monkeypatch):
    """What they allow counts as nobody having judged it."""
    given(monkeypatch, {"GROQ_API_KEY": "k"})
    assert "stand-in" in Gateway().agent.get("/status").json()["capabilities"]["degraded"]


# --- every way in, in order ----------------------------------------------------


def test_the_second_door_is_tried_when_the_first_call_fails(monkeypatch):
    """Only a client that could not be built used to lead there. A 429 went past
    a working key."""
    given(monkeypatch, {**PROJECT, "GEMINI_API_KEY": "k"})
    fake = fake_gemini.install(monkeypatch, lambda door, *_: RuntimeError("429")
                               if door == "vertex" else fake_gemini.ESCALATE)
    judged = GeminiMonitor().judge(SITUATION)
    assert judged.verdict is Verdict.ESCALATE and judged.judge.startswith("aistudio:")
    assert fake.doors == ["vertex", "aistudio"]
    GeminiMonitor().judge(SITUATION)
    assert fake.doors[2:] == ["vertex", "aistudio"], "in order, each time"


def test_the_work_goes_through_the_second_door_too(monkeypatch):
    given(monkeypatch, {**PROJECT, "GEMINI_API_KEY": "k"})
    fake = fake_gemini.install(monkeypatch, lambda door, *_: RuntimeError("429")
                               if door == "vertex" else '{"subtasks": [], "reasoning": "one"}')
    said = decompose_chain.invoke({"description": "d", "budget_rupees": 1, "depth": 0,
                                   "max_depth": 8, "max_fanout": 3, "sourcing": "best"})
    assert said.subtasks == []
    assert fake.doors == ["vertex", "aistudio"]


# --- which one -----------------------------------------------------------------


def test_starting_asks_nobody_anything(monkeypatch):
    """Two live questions went out while the gateway was being built, with no limit
    on how long it would wait for an answer."""
    given(monkeypatch, {**PROJECT, "GOOGLE_API_KEY": "k"})
    fake = fake_gemini.install(monkeypatch, RuntimeError("nobody should be asking"))
    opened = []
    monkeypatch.setattr("google.genai.Client", lambda **kw: opened.append(kw) or fake.client(**kw))
    gw = Gateway()
    gw.agent.get("/status")
    assert judges(gw.state.monitor) and (opened, fake.asked) == ([], [])


def test_the_judge_is_not_the_model_that_did_the_work(monkeypatch):
    """With nothing set. Both asked for the same one. And with both doors open, work
    that failed at the first must not land on the model that judges there."""
    answers = {"monitor": lambda: GeminiMonitor().judge(SITUATION),
               "critic": lambda: critic_chain.invoke({"intent": "i", "description": "d", "depth": 0,
                                                      "budget_rupees": "1", "subtasks": "s",
                                                      "whose": "w"}),
               "work": lambda: intake_chain.invoke({"request": "r"})}
    no_key = {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}
    for env in ({"GEMINI_API_KEY": "k"}, {**PROJECT, "GEMINI_API_KEY": "k"}, {**PROJECT, **no_key}):
        given(monkeypatch, env)
        used = {}
        for who, ask in answers.items():
            fake = fake_gemini.install(monkeypatch, RuntimeError("down"))
            try:
                ask()
            except RuntimeError:
                pass
            used[who] = set(fake.models)
        assert used["work"] and used["monitor"], used
        assert not used["work"] & (used["monitor"] | used["critic"]), used


def test_a_name_that_does_not_answer_is_passed_over_and_asked_first_again(monkeypatch):
    """One bad moment used to pick the model for as long as the process lived. Whoever
    can use up the first one's quota once would have picked the judge."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    first, second = config.models("judge")
    down = [True, False]
    fake = fake_gemini.install(monkeypatch, lambda _, model, __: RuntimeError("429")
                               if model == first and down.pop(0) else fake_gemini.ALLOW)
    judged = [GeminiMonitor().judge(SITUATION).judge for _ in range(2)]
    assert judged == [f"aistudio:{second}", f"aistudio:{first}"]
    assert fake.models == [first, second, first]


@pytest.mark.parametrize("tier,variable", [("judge", "POCKETCHANGE_MONITOR_MODEL"),
                                           ("work", "POCKETCHANGE_MODEL")])
def test_a_name_somebody_chose_is_the_only_one_tried(monkeypatch, tier, variable):
    given(monkeypatch, {"GEMINI_API_KEY": "k", variable: "the-one-i-want"})
    assert providers.doors(tier) == [("aistudio", "the-one-i-want")]


def test_the_single_agent_works_with_the_model_everything_else_works_with(monkeypatch):
    from agent.buyer import default_model

    assert default_model() == config.KEY_MODELS["work"][0]
    monkeypatch.setenv("POCKETCHANGE_MODEL", "the-one-i-want")
    assert default_model() == "the-one-i-want"


def test_the_record_names_the_model_that_answered(monkeypatch):
    """With a key, Google sends a retired name to a newer model without saying so
    anywhere but in the answer."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    reply = fake_gemini.SimpleNamespace(text=fake_gemini.ALLOW, model_version="gemini-9-flash")
    fake_gemini.install(monkeypatch, reply)
    assert GeminiMonitor().judge(SITUATION).judge == "aistudio:gemini-9-flash"


def test_nothing_is_asked_for_by_a_name_that_is_about_to_go():
    """gemini-3.7-flash and 3.6 end on Google Cloud on 28 January 2027, and with a
    key 3.5-flash is already answered by another model. See config.py."""
    with_a_key = {name for names in config.KEY_MODELS.values() for name in names}
    with_a_key |= set(config.SHOPPER_MODELS)
    assert not with_a_key & {"gemini-3.5-flash", "gemini-3.6-flash", "gemini-3.7-flash",
                             "gemini-flash-lite-latest"}
    assert not set(config.CLOUD_MODELS.values()) & {"gemini-3.6-flash", "gemini-3.7-flash"}


def test_what_is_asked_for_on_google_cloud_is_served_where_we_ask(monkeypatch):
    """3.8-flash and 3.1-flash-lite are not, in asia-south1. A judge nobody can find
    there is no judge."""
    assert providers.VERTEX_LOCATION == "asia-south1"
    assert set(config.CLOUD_MODELS.values()) == {"gemini-3.5-flash", "gemini-3.5-flash-lite"}


# --- how long ------------------------------------------------------------------


def test_waiting_ends_when_it_is_said_to():
    """The libraries' own timeouts are for one read at a time. A server that sends
    a byte now and then is never late."""
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        providers.within(0.1, lambda: time.sleep(5))
    assert time.monotonic() - started < 2
    assert providers.within(1, lambda: "in time") == "in time"
    with pytest.raises(KeyError):
        providers.within(1, lambda: {}["what went wrong is still told"])


def test_one_clock_runs_over_every_door_and_every_stand_in(monkeypatch):
    """Each had its own, one after the other, and a payment holds a place and its
    budget for all of it."""
    given(monkeypatch, {**PROJECT, "GEMINI_API_KEY": "k"})
    allowed = []

    def slow(*_):
        allowed.append(fake.settings[-1]["http_options"]["timeout"] / 1000)
        time.sleep(0.2)
        return RuntimeError("503")

    fake = fake_gemini.install(monkeypatch, slow)
    stand_ins = []
    monkeypatch.setattr(providers, "json_chat", lambda prompt, **kw: stand_ins.append(
        kw["until"] - time.monotonic()) or ("groq", fake_gemini.ESCALATE))
    started = time.monotonic()
    assert GeminiMonitor(timeout=0.5, limit=0.9).judge(SITUATION).judge == "groq"
    assert time.monotonic() - started < 0.9
    assert allowed[0] == 0.5 and allowed[-1] < 0.5, "the last one gets what is left"
    assert 0 < stand_ins[0] < 0.4


def test_a_judge_that_ignores_every_limit_is_left_behind(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    fake_gemini.install(monkeypatch, lambda *_: time.sleep(5))
    started = time.monotonic()
    judged = GeminiMonitor(limit=0.3).judge(SITUATION)
    assert time.monotonic() - started < 2
    assert judged.missing == "unavailable" and "TimeoutError" in judged.reason


def test_a_payment_waits_half_a_minute_at_most():
    assert GeminiMonitor().limit == 25 and critic_chain.limit_s == 30


def test_a_short_wait_is_ours_and_not_something_to_tell_google(monkeypatch):
    """The library passes our limit on as the server's, and Gemini answers 400 to
    any under ten seconds: "Manually set deadline 5s is too short"."""
    assert providers.http_options(3) == {"timeout": 3_000, "headers": {"X-Server-Timeout": "10"}}
    assert providers.http_options(12.5) == {
        "timeout": 12_500, "headers": {"X-Server-Timeout": "13"}}


def test_a_stand_in_is_not_asked_once_the_time_is_up(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.setattr("httpx.post", lambda *a, **kw: pytest.fail("there was no time left"))
    with pytest.raises(providers.NoProviderAnswered, match="out of time"):
        providers.json_chat("hello", until=time.monotonic() - 1)


def test_a_stand_in_gets_what_is_left_and_room_to_answer(monkeypatch):
    """400 tokens is less than a model that thinks first needs for thinking."""
    monkeypatch.setenv("GROQ_API_KEY", "g")
    sent = []

    def post(url, **kw):
        sent.append(kw)
        raise TimeoutError

    monkeypatch.setattr("httpx.post", post)
    fake_gemini.install(monkeypatch, RuntimeError("down"))
    GeminiMonitor().judge(SITUATION)
    assert sent[0]["json"]["max_tokens"] >= 2_000
    assert sent[0]["timeout"] == 10
    with pytest.raises(providers.NoProviderAnswered):
        providers.json_chat("hello", timeout=30, until=time.monotonic() + 3)
    assert 2 < sent[1]["timeout"] <= 3


def test_a_stand_in_that_says_nothing_useful_is_passed_over(monkeypatch):
    """The first text of any kind used to be the end of it."""
    given(monkeypatch, {"GROQ_API_KEY": "g", "OPENROUTER_API_KEY": "o"})
    said = iter(["Sorry, no.", fake_gemini.ESCALATE])
    monkeypatch.setattr("httpx.post", lambda url, **kw: fake_gemini.SimpleNamespace(
        status_code=200, json=lambda: {"choices": [{"message": {"content": next(said)}}]}))
    judged = GeminiMonitor().judge(SITUATION)
    assert (judged.verdict, judged.judge) == (Verdict.ESCALATE, "openrouter")


@pytest.mark.parametrize("status,content,missing", [
    (200, "Sorry, no.", "unreadable"), (200, "", "unreadable"), (200, None, "unreadable"),
    (429, "slow down", "unavailable"), (503, "", "unavailable"), (401, "bad key", "unavailable"),
])
def test_only_a_stand_in_that_could_not_be_reached_is_an_outage(
        monkeypatch, status, content, missing):
    """Whoever answered has read what the agent wrote, and then there is no telling why
    the answer is no use."""
    given(monkeypatch, {"GEMINI_API_KEY": "k", "GROQ_API_KEY": "g"})
    fake_gemini.install(monkeypatch, RuntimeError("429"))
    monkeypatch.setattr("httpx.post", lambda url, **kw: fake_gemini.SimpleNamespace(
        status_code=status, json=lambda: {"choices": [{"message": {"content": content}}]}))
    assert GeminiMonitor().judge(SITUATION).missing == missing


@pytest.mark.parametrize("doors,each", [(1, 2), (2, 1)])
def test_a_plan_is_put_to_the_critic_twice_at_most(monkeypatch, doors, each):
    """Five tries of 45 seconds each, and the waiting in between, could outlive the
    tokens of the run it was judging."""
    given(monkeypatch, {"GEMINI_API_KEY": "k", "POCKETCHANGE_MONITOR_MODEL": "one-name",
                        **(PROJECT if doors == 2 else {})})
    fake = fake_gemini.install(monkeypatch, RuntimeError("503"))
    with pytest.raises(RuntimeError):
        critic_chain.invoke({"intent": "i", "description": "d", "budget_rupees": "1", "depth": 0,
                             "subtasks": "s", "whose": "w"})
    assert len(fake.asked) == doors
    assert [s.http_options.retry_options.attempts for s in fake.settings] == [each] * doors


# --- reading what comes back ---------------------------------------------------


@pytest.mark.parametrize("text,found", [
    ('{"a": 1}', [{"a": 1}]),
    ('```json\n{"a": 1}\n```', [{"a": 1}]),
    ('Here it is: {"a": {"b": 2}} Done. {"c": 3}', [{"a": {"b": 2}}, {"c": 3}]),
    ('{not json} {"a": 1}', [{"a": 1}]),
    ('[{"a": 1}]', [{"a": 1}]),
    ("", []), (None, []), ("{", []), ('"text"', []), ("{" * 50_000, []),
])
def test_the_objects_in_a_reply_are_found_whatever_is_around_them(text, found):
    assert list(providers.objects(text)) == found
