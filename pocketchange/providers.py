"""Somewhere else to ask when the first model will not answer.

Gemini's free tier is 15 requests a minute, and that has been the binding
constraint on this project throughout - not correctness, not design, quota. A
demo that dies mid-judging because a decomposition hit a 429 is a demo that
failed for the least interesting possible reason.

So this is a chain, not a spare. Measured while writing it, with real keys:

    groq        OK  0.7s
    openrouter  OK  3.0s
    cerebras    HTTP 402  payment required
    sambanova   HTTP 429  rate limit exceeded

Two of four were unavailable at that moment. A single fallback would have been a
coin toss; the chain simply walks past both.

All four speak the OpenAI chat-completions shape, so one adapter covers them.
Model names are pinned to what each provider actually served when this was
written - `GET /models` on each, not a blog post - and every one is overridable,
because those lists churn. A wrong name returns 400 and the chain moves on,
which is the failure mode you want.

This lives in the trusted layer because the monitor uses it too, and the monitor
must never import from `agent/`.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable, Generic, Iterator, TypeVar

from . import config

T = TypeVar("T")


@dataclass(frozen=True)
class Provider:
    name: str
    env: str
    base: str
    model: str
    # Some gateways want a referer; OpenRouter is happier with one.
    extra_headers: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> str:
        return os.environ.get(self.env, "").strip()

    def model_name(self) -> str:
        return os.environ.get(f"{self.env}_MODEL", "").strip() or self.model


# Order is deliberate: fastest first, measured rather than assumed.
FALLBACKS: tuple[Provider, ...] = (
    Provider("groq", "GROQ_API_KEY",
             "https://api.groq.com/openai/v1", "openai/gpt-oss-20b"),
    Provider("openrouter", "OPENROUTER_API_KEY",
             "https://openrouter.ai/api/v1", "openai/gpt-oss-20b",
             (("HTTP-Referer", "https://github.com/Somay-kousis/Pocket-Change"),
              ("X-Title", "Pocket Change"))),
    Provider("cerebras", "CEREBRAS_API_KEY",
             "https://api.cerebras.ai/v1", "gpt-oss-120b"),
    Provider("sambanova", "SAMBANOVA_API_KEY",
             "https://api.sambanova.ai/v1", "Meta-Llama-3.3-70B-Instruct"),
)


class NoProviderAnswered(Exception):
    """Every configured provider refused, timed out, or is not configured."""


class Unreadable(Exception):
    """Somebody answered, and not in a way anybody could read."""


class Refused(Exception):
    """A provider would not answer this text. It was reached, and it read it."""


# --- Gemini: two doors to the same models ------------------------------------
#
# AI Studio (generativelanguage.googleapis.com) takes an API key and is metered
# on a free tier that has nothing to do with GCP billing: 15 requests a minute
# on flash-lite, and only 20 A DAY on flash. That daily cap is the reason this
# project ran on the weaker lite model throughout.
#
# Vertex (aiplatform.googleapis.com) is the same family through GCP, billed to
# the project and paid by credits. Higher quotas, and `gemini-3.5-flash` is
# actually reachable, so that is what judges there. It is also the only one of the
# two that shows up as Google Cloud usage at all - the API-key path never touches
# the project.
#
# So Vertex first when a project is configured, AI Studio second, and the
# OpenAI-compatible chain above as the last resort. In that order for every
# question: only a client that could not be built used to lead to the second door,
# and a call that failed went straight past it.

VERTEX_LOCATION = os.environ.get("POCKETCHANGE_VERTEX_LOCATION", "asia-south1")
VERTEX_MODEL = os.environ.get("POCKETCHANGE_VERTEX_MODEL", "") or config.CLOUD_MODELS["work"]
VERTEX_JUDGE_MODEL = (os.environ.get("POCKETCHANGE_VERTEX_JUDGE_MODEL", "")
                      or config.CLOUD_MODELS["judge"])


def vertex_available() -> bool:
    """A project to bill, and not explicitly switched off.

    A project is also what Firestore needs, so one that is there only for the store
    has to be able to say so: POCKETCHANGE_NO_VERTEX=1.
    """
    if os.environ.get("POCKETCHANGE_NO_VERTEX"):
        return False
    return bool(os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip())


def doors(tier: str = "work", model: str = "") -> list[tuple[str, str]]:
    """(door, model) for every way there is to ask Gemini, in the order to try them.

    `model` is one somebody asked for by name. It is for the API key: what a
    project asks for is set by the environment.
    """
    found = []
    if vertex_available():
        found.append(("vertex", VERTEX_JUDGE_MODEL if tier == "judge" else VERTEX_MODEL))
    if config.gemini_key():
        found += [("aistudio", name) for name in ((model,) if model else config.models(tier))]
    return found


def _open(door: str) -> Any:
    from google import genai

    if door == "vertex":
        return genai.Client(vertexai=True, location=VERTEX_LOCATION,
                            project=os.environ["GOOGLE_CLOUD_PROJECT"].strip())
    return genai.Client(api_key=config.gemini_key())


def gemini_client(fallback_model: str = "", *, tier: str = "work") -> tuple[Any, str, str]:
    """(client, model, flavour) for the first door there is.

    Returns the flavour so a caller can say which one answered rather than
    leaving it to be guessed from timing.
    """
    door, model = doors(tier, fallback_model)[0]
    return _open(door), model, door


def model_reachable() -> bool:
    """Is there any model this process can ask? The one answer, for every layer.

    Each of them used to look for itself, under the names it happened to know, so a
    critic was announced as live beside a monitor that was not configured.
    """
    return bool(doors() or configured())


# --- asking ------------------------------------------------------------------


@dataclass(frozen=True)
class Answer(Generic[T]):
    said: T
    by: str                       # door and model, or the stand-in's name
    stand_in: bool = False


@dataclass(frozen=True)
class Question(Generic[T]):
    """One thing to ask, who to ask it of, and how long to wait.

    The monitor and the agent's chains each had a loop of their own for this, and
    each had its own way of losing an answer.
    """

    prompt: str
    tier: str
    # Turns an answer into what the caller wants, or raises ValueError.
    read: Callable[[Any], T]
    # Makes the library's settings from a number of seconds and of attempts.
    settings: Callable[[float, int], Any]
    model: str = ""
    each: float = 45.0            # seconds, for one call
    limit: float = math.inf       # seconds, for all of it
    tries: int = 5                # requests to Gemini in all, shared out over its doors
    hint: str = ""                # what only the stand-ins are told

    def ask(self) -> Answer[T]:
        """Each door in turn and then the stand-ins, until an answer can be read.

        Raises Refused or Unreadable when somebody was reached and there is no answer
        to show for it. Anything else means that nobody could be asked.
        """
        if self.limit == math.inf:
            return self._ask(math.inf)
        # Ours ends a little before the hard stop, so that an answer nobody could
        # read is still told apart from nobody having answered.
        until = time.monotonic() + self.limit * 0.95
        return within(self.limit, lambda: self._ask(until))

    def _ask(self, until: float) -> Answer[T]:
        failed: Exception | None = None
        unread = ""
        ways = doors(self.tier, self.model)[:self.tries]
        for way in (*ways, None):
            left = until - time.monotonic()
            if left <= 0:
                break
            try:
                reply, by = (self._gemini(*way, left, self.tries // len(ways)) if way
                             else self._stand_in(left))
            except Refused:
                # It was reached, and it will not answer this. The text is the agent's,
                # so looking for somebody who will is letting the agent choose.
                raise
            except Unreadable as exc:
                unread = str(exc)
                continue
            except Exception as exc:  # noqa: BLE001 - the libraries raise many types
                failed = failed or exc
                continue
            try:
                return Answer(self.read(reply), by, stand_in=way is None)
            except ValueError as exc:
                unread = str(exc)
        if unread:
            raise Unreadable(unread)
        raise failed or TimeoutError("there was no time to ask anybody")

    def _gemini(self, door: str, model: str, left: float, attempts: int) -> tuple[Any, str]:
        reply = _open(door).models.generate_content(
            model=model, contents=self.prompt,
            config=self.settings(min(self.each, left), attempts))
        why = _refusal(reply)
        if why:
            raise Refused(why)
        parsed = getattr(reply, "parsed", None)
        return (reply.text if parsed is None else parsed,
                f"{door}:{getattr(reply, 'model_version', None) or model}")

    def _stand_in(self, left: float) -> tuple[Any, str]:
        name, text = json_chat(self.prompt + self.hint, timeout=self.each,
                               until=time.monotonic() + left, usable=self._can_read)
        return text, name

    def _can_read(self, text: str) -> bool:
        try:
            self.read(text)
        except ValueError:
            return False
        return True


# How an answer ends when what was about to be said is something the provider does
# not allow.
_NOT_ALLOWED = frozenset({"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"})


def _refusal(reply: Any) -> str:
    """Why a provider would not answer, or "".

    The library raises nothing for this. It hands back an empty text, like any other
    empty answer, and says why only if asked.
    """
    def word(reason: Any) -> str:
        return str(getattr(reason, "value", reason) or "")

    asked = word(getattr(getattr(reply, "prompt_feedback", None), "block_reason", None))
    first = next(iter(getattr(reply, "candidates", None) or ()), None)
    ended = word(getattr(first, "finish_reason", None))
    return asked or (ended if ended in _NOT_ALLOWED else "")


def within(seconds: float, work: Callable[[], T]) -> T:
    """Do this, and stop waiting for it after so many seconds.

    The HTTP libraries' own timeouts are for one read at a time, so a server that
    sends a byte now and then is never late, and looking up a name has no limit at
    all. What is left behind here ends by itself, and nobody waits for it.
    """
    answer: Future[T] = Future()

    def run() -> None:
        try:
            answer.set_result(work())
        except BaseException as exc:  # noqa: BLE001 - it belongs to whoever is waiting
            answer.set_exception(exc)

    threading.Thread(target=run, daemon=True, name="asking-a-model").start()
    return answer.result(timeout=seconds)


def http_options(seconds: float) -> dict[str, Any]:
    """Wait this long, in the library's terms.

    It passes our limit on to the server as the server's own, and Gemini answers 400
    to any under ten seconds: "Manually set deadline 5s is too short". So the
    server is told ten, and we stop waiting when we said we would.
    """
    return {"timeout": round(seconds * 1000),
            "headers": {"X-Server-Timeout": str(max(10, math.ceil(seconds)))}}


# More of a reply than this is never looked at. What is asked for is a few lines, and
# looking for an object in a runaway reply takes time no limit above can take back.
MOST_OF_A_REPLY = 20_000


def objects(text: str | None) -> Iterator[dict[str, Any]]:
    """Every JSON object in a reply, in order, without the ones inside another.

    Models put theirs in a code fence, or say a word before or after it, and none of
    that changes what it says.
    """
    text = (text or "")[:MOST_OF_A_REPLY]
    at = text.find("{")
    while at >= 0:
        end = at + 1
        try:
            found, end = json.JSONDecoder().raw_decode(text, at)
            yield found
        except (ValueError, RecursionError):
            pass
        at = text.find("{", end)


def configured() -> list[Provider]:
    return [p for p in FALLBACKS if p.key]


def json_chat(prompt: str, *, max_tokens: int = 2048, timeout: float = 30.0,
              until: float = math.inf,
              usable: Callable[[str], bool] = lambda text: True) -> tuple[str, str]:
    """Ask each configured provider in turn for one JSON object.

    `timeout` is for each of them, `until` is for all of them together, on
    time.monotonic(). 2048 tokens because some of these think before they answer,
    and what they think is counted too. One whose answer is not `usable` is passed
    over like one that gave none: the first text of any kind used to be the end of it.

    Returns (provider name, raw text). Raises NoProviderAnswered if none did -
    deliberately, rather than returning something empty: a caller that cannot
    tell "no answer" from "the answer was nothing" is how a degenerate response
    became a confident decision once already in this project. Raises Unreadable
    if somebody did, and it was no use.
    """
    import httpx

    attempts: list[str] = []
    answered = False
    for provider in configured():
        left = until - time.monotonic()
        if left <= 0:
            attempts.append(f"{provider.name}: out of time")
            break
        headers = {
            "Authorization": f"Bearer {provider.key}",
            "Content-Type": "application/json",
            **dict(provider.extra_headers),
        }
        body = {
            "model": provider.model_name(),
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        try:
            response = httpx.post(f"{provider.base}/chat/completions",
                                  headers=headers, json=body, timeout=min(timeout, left))
        except Exception as exc:  # noqa: BLE001 - a dead provider is not an error here
            attempts.append(f"{provider.name}: {type(exc).__name__}")
            continue

        if response.status_code != 200:
            attempts.append(f"{provider.name}: HTTP {response.status_code}")
            continue

        try:
            text = response.json()["choices"][0]["message"]["content"]
        except Exception:  # noqa: BLE001
            attempts.append(f"{provider.name}: unreadable response")
            continue

        answered = True
        if not (text or "").strip():
            attempts.append(f"{provider.name}: empty")
            continue
        if not usable(text):
            attempts.append(f"{provider.name}: no use")
            continue
        return provider.name, text

    what = f" ({'; '.join(attempts)})" if attempts else ""
    if answered:
        raise Unreadable(f"no fallback provider gave a usable answer{what}")
    raise NoProviderAnswered(f"no fallback provider answered{what}")


def json_object(prompt: str, **kw) -> tuple[str, dict]:
    """json_chat, parsed. Raises ValueError when there is no object in the reply."""
    name, text = json_chat(prompt, **kw)
    found = next(objects(text), None)
    if found is None:
        raise ValueError(f"no JSON object in the reply from {name}")
    return name, found
