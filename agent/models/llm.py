"""Model construction: retries, and one quota bucket per parallel agent.

RabbitHole's models/llm.py is a provider factory across Groq, Gemini, Cerebras,
SambaNova and OpenRouter, and its perspective nodes alternate EVEN/ODD endpoints
"to prevent concurrent rate limits in parallel execution". That comment turned out
to be the single most useful line in the repo for us.

We have one provider, so the equivalent levers are two:

  * retry with backoff, for transient 429 and 503
  * a distinct model NAME per parallel agent, because free-tier quotas are
    enforced per model - six agents sharing one name queue behind one bucket

Neither rescues a *daily* cap. gemini-3.5-flash allowed 20 generate_content calls
per day on the free tier, and one fan-out errand spends more than that alone,
which is why a lite model does the work.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from google.adk.models import Gemini
from google.genai import types
from pydantic import BaseModel

from pocketchange import config, providers

# 5 attempts from 2s, doubling to a 60s ceiling. Covers a 429's typical ~15-25s
# retry-after and rides out a short capacity spike without hanging a demo.
RETRY = types.HttpRetryOptions(
    attempts=5,
    initial_delay=2.0,
    max_delay=60.0,
    exp_base=2.0,
    http_status_codes=[429, 500, 502, 503, 504],
)


def resilient(model_name: str) -> Gemini:
    """A Gemini model that survives rate limits and capacity spikes."""
    return Gemini(model=model_name, retry_options=RETRY)


def fleet(count: int) -> tuple[str, ...]:
    """One model name per agent, so each draws on its own quota."""
    return config.spread_models(count)


# --- the chain idiom ------------------------------------------------------
#
# RabbitHole writes a node's model call as
#
#     chain = ChatPromptTemplate.from_messages([("system", PROMPT)]) \
#             | MODEL.with_structured_output(Schema)
#     result = chain.invoke({"topic": ...})
#
# built once at module scope and invoked inside the node. That shape is worth
# keeping - the prompt, the model and the output schema are declared together and
# read as one thing - but it is LangChain, and we are on google-genai.
#
# StructuredChain is the same idiom against genai's response_schema, so node code
# below looks like node code there.


@dataclass
class StructuredChain:
    """A system prompt bound to a model and a response schema.

    `invoke(variables)` formats the prompt, calls the model, and returns a
    validated pydantic object - never a string that still needs parsing. It raises
    providers.Unreadable when somebody answered in another shape, and anything else
    when nobody answered.
    """

    system: str
    schema: type[BaseModel]
    model: str = ""             # "" leaves the choice to pocketchange/config.py
    human: str = ""
    max_output_tokens: int = 2048
    # "work", or "judge" for what weighs somebody else's work.
    tier: str = "work"
    timeout_ms: int = 45_000
    tries: int = 5
    limit_s: float = math.inf   # for everything together, the stand-ins included

    def invoke(self, variables: dict) -> BaseModel:
        config.load()
        prompt = self.system.format(**variables)
        if self.human:
            prompt = f"{prompt}\n\n{self.human.format(**variables)}"
        return providers.Question(
            prompt, self.tier, read=self._read, settings=self._settings, model=self.model,
            each=self.timeout_ms / 1000, limit=self.limit_s, tries=self.tries,
            hint=self._in_words()).ask().said

    def _settings(self, seconds: float, attempts: int) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=self.schema,
            # A ceiling on the reply, because without one this model
            # occasionally runs away: a 21 KB response was observed in which
            # a free-text field rambled for pages and the actual structured
            # list came back empty. Truncation makes that invalid JSON, which
            # is an answer nobody can read - far better than a degenerate
            # answer arriving as a confident, well-formed empty result.
            max_output_tokens=self.max_output_tokens,
            # A timeout, because a hang is not an exception. A run whose
            # decompose call never returns simply stops growing: no error,
            # no terminal event, and a console that cannot tell "thinking"
            # from "dead". Observed at 75 seconds and still climbing.
            http_options=types.HttpOptions(
                retry_options=RETRY.model_copy(update={"attempts": attempts}),
                **providers.http_options(seconds)),
        )

    def _read(self, answer: Any) -> BaseModel:
        """The library hands back the object when it could make one, and the text when
        it could not. Half an object is never passed on."""
        if isinstance(answer, self.schema):
            return answer
        found = next(providers.objects(answer), None)
        if found is None:
            raise ValueError("the reply holds no JSON object")
        return self.schema.model_validate(found)

    def _in_words(self) -> str:
        """The stand-ins take no schema, so it is described to them instead of
        enforced. What they answer is validated like anything else."""
        return ("\n\nReply with a single JSON object matching this JSON Schema. No prose, "
                f"no code fence.\n{json.dumps(self.schema.model_json_schema())}")
