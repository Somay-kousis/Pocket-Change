"""A stand-in for google.genai, so the real monitor and the real chains can run.

It keeps what it was asked, by which door and for which model, and answers what a
test tells it to. Nothing here decides anything: the code under test is ours.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import Any, Callable

ALLOW = '{"verdict": "allow", "reason": "fits", "confidence": 0.9}'
ESCALATE = '{"verdict": "escalate", "reason": "forty boxes", "confidence": 0.9}'


class _Loose(dict):
    """The library's typed settings, as something a test can read either way."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.__dict__.update(kw)


class FakeGemini:
    """`answer` is a reply, an exception to raise, or a function of (door, model,
    prompt) that returns either."""

    def __init__(self, answer: Any = ALLOW) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str]] = []        # (door, model), in order
        self.prompts: list[str] = []
        self.settings: list[Any] = []

    def client(self, **opened: Any) -> SimpleNamespace:
        door = "vertex" if opened.get("vertexai") else "aistudio"

        def generate_content(*, model: str, contents: str, config: Any = None) -> Any:
            self.asked.append((door, model))
            self.prompts.append(contents)
            self.settings.append(config)
            said = self.answer(door, model, contents) if callable(self.answer) else self.answer
            if isinstance(said, BaseException):
                raise said
            return said if isinstance(said, SimpleNamespace) else SimpleNamespace(text=said)

        return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))

    @property
    def doors(self) -> list[str]:
        return [door for door, _ in self.asked]

    @property
    def models(self) -> list[str]:
        return [model for _, model in self.asked]


def install(monkeypatch, answer: Any | Callable[..., Any] = ALLOW) -> FakeGemini:
    import google

    fake = FakeGemini(answer)
    module, kinds = types.ModuleType("google.genai"), types.ModuleType("google.genai.types")
    for name in ("GenerateContentConfig", "HttpOptions"):
        setattr(kinds, name, _Loose)
    module.Client, module.types = fake.client, kinds
    monkeypatch.setitem(sys.modules, "google.genai", module)
    monkeypatch.setitem(sys.modules, "google.genai.types", kinds)
    monkeypatch.setattr(google, "genai", module, raising=False)
    return fake


def blocked(prompt: str | None = None, ended: str | None = None, text: str | None = None
            ) -> SimpleNamespace:
    """An answer a provider would not give: for what was asked, or for what it was
    about to say. Checked against google-genai 2.34, where text is None for both."""
    return SimpleNamespace(
        text=text,
        prompt_feedback=SimpleNamespace(block_reason=prompt) if prompt else None,
        candidates=[SimpleNamespace(finish_reason=ended)] if ended else None)
