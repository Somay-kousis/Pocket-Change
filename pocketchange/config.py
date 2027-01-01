"""Environment loading, credential names, and which models are asked for.

Google hands out API keys under two different names depending on where you got
them. AI Studio calls it GEMINI_API_KEY; Google Cloud calls it GOOGLE_API_KEY.
They are not interchangeable in practice - a Cloud key only works if the
Generative Language API is enabled on that project, while an AI Studio key
arrives working.

So GEMINI_API_KEY wins when both are present. A key that came from AI Studio is
the one more likely to function, and silently preferring a broken Cloud key
produces a PERMISSION_DENIED that looks like a code fault.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"


def load(env_file: Path | None = None) -> dict[str, bool]:
    """Load .env and normalise credential names. Returns what is configured.

    Never returns or logs a value - only whether each one is present. Secrets
    that reach a log are secrets that have been disclosed.
    """
    # An explicit opt-out, for tests. conftest.py scrubs credentials from the
    # environment so the suite cannot reach the network - and then this function
    # helpfully put them straight back, because it is called again inside every
    # model invocation. A test that believes it is offline and is not is worse
    # than no isolation at all: it is slow, it spends quota, and it passes for
    # reasons nobody intended.
    if not os.getenv("POCKETCHANGE_NO_DOTENV"):
        _read(env_file or ENV_FILE)
    key = gemini_key()
    if key:
        # ADK looks for GOOGLE_API_KEY and nothing else. Whether the key came from
        # a file is not the point: the image has no file, and its key used to
        # stay under the one name nobody read.
        os.environ["GOOGLE_API_KEY"] = key
    return _status()


def gemini_key() -> str:
    """The key for Gemini, under whichever of its two names it was given. "" if
    there is none."""
    return (os.getenv("GEMINI_API_KEY", "").strip()
            or os.getenv("GOOGLE_API_KEY", "").strip())


def _status() -> dict[str, bool]:
    return {
        "gemini": bool(gemini_key()),
        "razorpay": bool(os.getenv("RAZORPAY_KEY_ID") and os.getenv("RAZORPAY_KEY_SECRET")),
        "langfuse": bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")),
    }


def _read(path: Path) -> None:
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(path)
    except ImportError:
        _load_manually(path)


def _load_manually(path: Path) -> None:
    """Minimal .env parser, so config never hard-depends on python-dotenv."""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def report() -> str:
    """One line naming what is configured. Safe to print."""
    status = load()
    return "  ".join(f"{k}:{'yes' if v else 'NO'}" for k, v in status.items())


# --- which models -------------------------------------------------------------
#
# Read on 1 January 2027, from Google's own pages:
#   docs.cloud.google.com/gemini/platform/models/model-versions, and each model's
#   own page for the regions it is served from
#   ai.google.dev/gemini-api/docs/deprecations, now aistudio.google.com/docs/deprecations
#
#                           ends on Google Cloud         ends with an API key
#   gemini-3.8-flash        not before 2 Sep 2027        no date given
#   gemini-3.5-flash-lite   not before 21 Jul 2027       no date given
#   gemini-3.5-flash        not before 19 May 2027       gone, 3.6-flash answers for it
#   gemini-3.1-flash-lite   not before 7 May 2027        7 May 2027
#   gemini-helium           no date given                no date given
#   gemini-3.7-flash        28 Jan 2027                  gone, 3.8-flash answers for it
#   gemini-3.6-flash        28 Jan 2027                  no date given
#
# "work" splits a task, reads a request and plans. "judge" is the monitor and the
# critic. One lite model does all the work, whichever way it is reached, and is never
# asked to judge: a second opinion from whoever gave the first one is not one. That
# has to hold over both tables, because a question that fails at one door goes on to
# the other.

# Of the first four, only these two are served from asia-south1, which is where
# providers.py looks unless it is told otherwise. To have 3.8-flash judge there, set
# POCKETCHANGE_VERTEX_JUDGE_MODEL and, with it, POCKETCHANGE_VERTEX_LOCATION=global.
CLOUD_MODELS = {"work": "gemini-3.5-flash-lite", "judge": "gemini-3.5-flash"}

# Best first. On the free tier gemini-3.5-flash had 20 requests a day when this
# project ran into it, and lite far more, with each model counted by itself. So a
# judge that has used up its own has another one to ask.
KEY_MODELS = {
    "work": ("gemini-3.5-flash-lite",),
    "judge": ("gemini-3.8-flash", "gemini-3.1-flash-lite"),
}
_CHOSEN_BY = {"work": "POCKETCHANGE_MODEL", "judge": "POCKETCHANGE_MONITOR_MODEL"}

# Quotas are enforced PER MODEL, so parallel agents sharing one model name share
# one bucket and burst straight through it. RabbitHole spreads across alternating
# endpoints and five providers for exactly this reason; with a single provider the
# equivalent lever is distinct model names, one per parallel node. A "-latest" name
# is not one of those: it is another way to write a model that is here already.
SHOPPER_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-helium",
)


def spread_models(count: int) -> tuple[str, ...]:
    """One model name per parallel agent, so each draws on its own quota.

    Falls back to repeating the list if more agents are asked for than there are
    distinct models - degraded, but never wrong.
    """
    if count <= 0:
        return ()
    pool = SHOPPER_MODELS
    return tuple(pool[i % len(pool)] for i in range(count))


def models(tier: str) -> tuple[str, ...]:
    """What to ask for with an API key, in order. A name somebody chose is the only one.

    Nobody is asked anything here, and nothing is remembered. Each name used to be sent
    a question of its own while the gateway was starting, to see which one answered. An
    API that hung kept the gateway from starting, and one bad moment picked the model
    for as long as the process lived. Now every question starts at the first name and
    goes on to the next when the call fails.
    """
    chosen = os.getenv(_CHOSEN_BY[tier], "").strip()
    return (chosen,) if chosen else KEY_MODELS[tier]
