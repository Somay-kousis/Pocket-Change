# Contributing

## Set up

With [uv](https://docs.astral.sh/uv/), and Python 3.12 or 3.13:

```bash
git clone https://github.com/Somay-kousis/Pocket-Change && cd Pocket-Change
uv sync --locked --all-extras
uv run pytest -q tests/attacks
```

Without uv, `python3.12 -m venv .venv` and then
`.venv/bin/pip install -e ".[gcp,agent,mcp,trace,dev]"`.

Nothing in the suite needs a key or the network.

## Tests

The suite in three parts, which can run side by side:

```bash
uv run pytest -q tests/attacks
uv run pytest -q tests/test_[a-g]*.py
uv run pytest -q tests/test_[h-z]*.py
```

CI also runs these:

```bash
uv run ruff check .
uv run mypy                                             # the modules listed in pyproject.toml
uv run pytest -q -m online tests/test_packaging.py      # builds the wheel. Fetches packages
cd frontend && npm ci && npm test && npm run build      # commit dist with the source
```

## Changing how money is handled

That is `settlement.py`, the ledgers, `razorpay_client.py`, `idempotency.py`, `approvals.py`,
`token.py`, `policy.py` and the routes that use them.

1. **A failing test first**, written from what should happen. An expected value copied from
   what the code printed tests nothing.
2. **If it closes a hole, an attack test**, so that the hole stays closed.
3. **Check the money and not only the answer.** A 403 with an order behind it is a bug with
   good manners.
4. Say what happens if the process dies on any line of it.
5. **A new guard goes on the list** in `tests/guards.py`. `uv run python -m tests.guards` takes
   each of them out and sees whether a test notices. It takes minutes, so CI does it weekly.

Do not loosen, skip or delete a test to get a change in. If a test and the change disagree,
say so in the pull request, and we find out which of them is right.

## Writing an attack

[tests/attacks/conftest.py](tests/attacks/conftest.py) explains itself. In short: a case is
somebody trying to get money or authority they were not given, and it passes when they fail.

```python
@pytest.mark.agent                  # or seller, or network: who is attacking
def test_a_spent_token_buys_nothing_more(gw):
    payer = gw.delegate(gw.mandate()["token"], budget=5_000)
    assert gw.pay(payer, 5_000).status_code == 200
    before = gw.snapshot()
    gw.blocked(gw.pay(payer, 1, {"STA-A4-5": 1}), 402, before, audit="pay")
```

`gw.blocked` checks the answer, that no order was made, that no spend moved on any budget,
and that the refusal is in the audit. `tests/attacks/test_register.py` counts the cases, so a
new one means a new number there.

## How it is written

Read `pocketchange/settlement.py` and `tests/test_stopping.py`, and match them.

- Short functions. Less code is better than more.
- A comment says why, and often what used to go wrong. What the code does is in the code.
- Plain words, in comments and on screen. No sales words, no em dashes. Say what a thing
  does and where it stops working.
- Lines up to 100 characters.
- No new dependency without a reason that is written down next to it.
- A commit message is a plain sentence, and then why.

To change a dependency, edit `pyproject.toml` and write both files again. CI compares them.

```bash
uv lock
uv export --quiet --locked --no-emit-project --extra gcp --extra agent -o requirements.txt
```

## AI tools

Use them if you like. You have to be able to explain every line you send, why it is there and
what happens when it fails, without asking the tool. If you cannot, it is not ready.

## Something you found

A hole goes to [SECURITY.md](SECURITY.md) and not into an issue. Everything else is welcome
as an issue: what you did, what happened, what you expected, and what `GET /status` says.
