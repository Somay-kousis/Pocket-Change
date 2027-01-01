<div align="center">

# Pocket Change

### A spending limit an AI agent cannot pass.

**You hand an agent pocket change, not your wallet.**

<p align="center">
  <a href="https://github.com/Somay-kousis/Pocket-Change/actions/workflows/ci.yml"><img src="https://github.com/Somay-kousis/Pocket-Change/actions/workflows/ci.yml/badge.svg" alt="Checks" /></a>
  <img src="https://img.shields.io/badge/Python-3.12%20%7C%203.13-3776AB.svg" alt="Python 3.12 and 3.13" />
  <img src="https://img.shields.io/badge/Razorpay-test%20mode%20only-3395FF.svg" alt="Razorpay, test mode only" />
  <img src="https://img.shields.io/badge/licence-Apache--2.0-4a5a51" alt="Apache 2.0" />
</p>

<img src="assets/console.png" alt="A held payment in the console: who gets paid, how much, what was authorised, and two buttons" width="880">

</div>

Pocket Change sits between an AI agent and a payment API. A person sets one limit and the
gateway signs it. The agent can split the work between as many other agents as it likes, and none of them, alone or
together, can spend past it.

The agent is assumed to be compromised. It never holds a payment key. It holds a signed token
that it can make narrower and never wider.

**Test mode only.** Live payment keys are refused, and an order here is a request for payment
that nobody pays. What it does not do is [at the bottom](#limits).

## Try it

No account, no key, no network.

```bash
git clone https://github.com/Somay-kousis/Pocket-Change && cd Pocket-Change
python3.12 -m venv .venv && source .venv/bin/activate && pip install -e .
pocketchange serve
```

In a second terminal, sign a limit and spend from it:

```bash
source .venv/bin/activate
TOKEN=$(pocketchange sign --rupees 500 --for "printer paper" --to "Apex Traders")

curl localhost:8080/pay -H "X-AIP-Token: $TOKEN" -H "Content-Type: application/json" -d '{
  "amount_paise": 45000, "cart": {"STA-A4-5": 3}, "counterparty": "Apex Traders",
  "context": "three reams for the studio"}'
```

| Then try | What happens |
|---|---|
| the same request again | The same order comes back. Nothing is paid twice |
| `"amount_paise": 10000` and another cart | 402. ₹50 is left and it asked for ₹100 |
| another `counterparty` | 403. The token names who may be paid |
| stop the gateway, start it, send it again | The mandate still works, and what was spent is still spent |
| `pocketchange stop --everything --why testing` | Nothing is paid until `pocketchange start` |

The limit is good for an hour (`--hours` changes that), and amounts in requests are in paise, a
hundredth of a rupee. Without Razorpay test keys the orders are made up here.

The console is at [localhost:8080](http://localhost:8080), and `pocketchange serve` prints what
to sign in with the first time it runs. `pocketchange --help` has the rest.

For the whole idea at once, `python scripts/demo_funnel.py` splits a ₹6,00,000 task between 81
paying agents and then lets one more of them try to go over.

## What holds without any model

| | |
|---|---|
| **One limit over the whole tree** | One hold in the ledger covers the mandate and every budget handed down under it, or none of them. Eighty agents racing get the same answer as one |
| **Only narrower** | Every delegation is a signed block. Any agent can add one offline, and no agent can take one away |
| **Paid once** | Under one mandate the same cart, amount and supplier is one payment, whoever sends it again and however often |
| **A lost answer is not a no** | When the rail does not answer, the budget stays held until somebody knows |
| **A copied token is no use** | If it is made out to a key, each request has to be signed by that key, and works once |
| **Stop** | One token, one branch or everything, at the next payment |
| **A record you can check** | The audit is signed, and can be verified without asking the gateway |

The [threat model](docs/threat-model.md) has who we assume is against us, what each row rests
on, and a test for every one.

## How it works

```mermaid
flowchart LR
  P["a person"] -->|signs one limit| M["mandate ₹6,00,000"]
  subgraph U["assumed compromised"]
    M --> A["engineering ₹2,00,000"] --> L1["payer ₹22,222, may pay"]
    A --> L2["payer ₹22,222, may pay"]
    A -.-> S["looker ₹0, may search"]
  end
  S -.->|reads| W["pages written by sellers"]
  L1 --> G["gateway"]
  L2 --> G
  G --> B[("ledger and audit")]
  G -->|only it has the key| R["Razorpay"]
  G -.->|asks| H["a person"]
```

**Whoever reads pages cannot pay, and whoever pays cannot read pages.** They are siblings.
Under the payer, the reader could only have `search` if the payer had it too, and then one
agent would read hostile text and hold money. We built it that way once.

**A token is read before it is believed.** Anybody holding one can add a block with any logic in
it. A block that is not exactly what we write is refused before it runs.
[The format](docs/token-format.md).

**Nothing that matters is taken from the request.** How deep an agent is, comes from the number
of signed blocks. Which payment this is, comes from the payment. An agent that could state
either would.

**The split has limits of its own.** A model decides how a task is divided. It cannot divide it
into more money than there was, go deeper than eight, or send it somewhere a person did not
allow, and the whole plan is checked before anything in it is paid.

## Give it to your agent

An agent that speaks MCP gets two tools, `pay` and `what_is_left`. The token stays out of the
conversation.

```bash
pip install -e ".[mcp]"
pocketchange sign --rupees 2,000 --for "stationery for the studio" > studio.token
chmod 600 studio.token
```

```json
{"mcpServers": {"pocket-change": {
  "command": "/full/path/to/Pocket-Change/.venv/bin/pocketchange", "args": ["mcp"],
  "env": {"POCKETCHANGE_TOKEN_FILE": "/full/path/to/studio.token"}}}}
```

**If your agent can run commands or read your files, this is not enough.** It can read the
operator's credential next to the gateway and sign itself a limit. Run the gateway as another
user, in its container, or on another machine.

Python, plain HTTP and other languages are in [giving an agent some money](docs/agents.md). Set
`POCKETCHANGE_NOTIFY_URL` to a Slack webhook, or a Discord one with `/slack` at the end, and it
tells you when a payment waits for your answer.

## The second opinion

Two models can look at what is about to happen: one at each payment, beside what the person
authorised, and one at each plan, before any authority is made from it. The first can ask for
less, or for a person. The second can refuse a plan. Neither can allow what the rules refuse, so a payment is never made because a model
liked it.

Both are off until there is a model key: `pip install -e ".[agent]"` and `GEMINI_API_KEY` in `.env`.
Until then nobody judges, nothing waits for that reason, and every payment says so.

Models are wrong, slow, away, and can be talked to. When the monitor does not answer, a tenth
of a mandate may go through unjudged and the rest waits for a person. Every payment says
whether anybody judged it.

It was measured once, on twelve cases written by hand: it caught 4 of the 6 a person should have
seen and interrupted none of the 6 ordinary ones. That is too few to call either a rate, and the
default judge and its prompt have changed since. `python -m eval.monitor` runs the same twelve
with your own key.

## What it costs

About a quarter of a millisecond for the rules: the signatures, the scope, the budget, the
duplicate check and the hold. About two milliseconds for the whole request with its audit entry,
in memory on a laptop, and longer with a database somewhere else. A judge is a model call, so it
adds seconds. `python -m eval.latency` times it on your machine.

## Attacking it

`tests/attacks` holds 419 attempts to get money or authority nobody gave, from an agent
with a real token, a seller with a page, and a stranger with a network connection. 417 fail. 2
succeed: an agent that may hand on `pay` can pay, and anybody can start a run on a public demo.
Both are [limits](#limits), and the build breaks the day one of them stops succeeding.

`python -m tests.guards` asks the opposite question. It takes out the lines that stop all this,
one at a time, and something has to fail. The first time, 11 of 68 could go without a test
noticing.

Some of what it and two rounds of review found, all fixed, each with a test:

- An agent could approve its own held payment, and sign itself a new mandate.
- A timeout from the payment API gave the budget back, and the retry made a second order.
- On Firestore, two first payments at the same moment could both fit under a limit that had
  room for one.
- A cap written in slightly different words was not counted as a running total. One line of
  logic in a token could keep the gateway busy for seconds.
- A payment a person had refused went through when it was sent again.
- With the monitor down, the record said it had approved.
- Two suppliers of the same thing at the same price got one order between them.
- The page an operator signs in to ran whatever an agent had written into the audit.

The [attack register](eval/vectors.py) goes through the twelve attacks in
[arXiv:2604.15367](https://arxiv.org/abs/2604.15367): three defended, six partly, one open and
two with nothing here to act on, by our own reading.

## Limits

- **No real money.** Test keys only. An order counts as spent whether or not anybody pays it.
- **An agent with your shell is you.** It can read the operator's credential. Keep the gateway
  where the agent is not.
- **A name is a claim.** Who is being paid is what the agent says. A mandate that lists its
  suppliers limits the names it can say.
- **No price list.** Nothing checks that three reams cost ₹450.
- **Whoever may hand on `pay` can hand it to itself.** It still cannot pass the budget it has.
- **Without a key, a token is money.** Whoever copies it can spend what is left in it.
  `POCKETCHANGE_REQUIRE_HOLDER=1` takes no such tokens.
- **One gateway per store.** Two would each keep their own idea of the audit.
- **A public demo is public.** Visitors can write to everything it shows them.
- **Nobody outside has reviewed it.** Signing each request is our own addition to the protocol.

## More

| | |
|---|---|
| [Running it](docs/operations.md) | settings, Cloud Run, backups, keys, what to do when a payment is stuck |
| [Threat model](docs/threat-model.md) | who is against us, what holds, what does not |
| [The token](docs/token-format.md) | every line in one, and how to sign a request in another language |
| [The audit log](docs/audit-log.md) | what is written down and how to check it |
| [Decisions](docs/decisions.md) | why it is the way it is, and what each choice cost |
| [Contributing](CONTRIBUTING.md), [security](SECURITY.md) | |

## Built on

| | what we took |
|---|---|
| [Agent Identity Protocol](https://arxiv.org/abs/2603.24775) | delegation as a chain of signed blocks. It leaves the running total (§3.4) and replays (§6) to whoever runs it, and that is what this is |
| [Biscuit](https://www.biscuitsec.org/) | the tokens |
| [AI Control](https://arxiv.org/abs/2312.06942) | a trusted monitor beside an untrusted agent, and reporting both of its numbers |
| [CaMeL](https://arxiv.org/abs/2503.18813) | keeping what is read away from what acts |
| [Spotlighting](https://arxiv.org/abs/2403.14720) | marking other people's text. [It fails against attacks that know about it](https://arxiv.org/abs/2510.09023), so nothing rests on it |
| [AgentDojo](https://arxiv.org/abs/2406.13352) | the shapes of injection we test with |
| [RFC 6962](https://www.rfc-editor.org/rfc/rfc6962) and [C2SP](https://c2sp.org/tlog-checkpoint) | an audit log other programs can check |

Others work on the same gap. [SatGate](https://github.com/SatGate-io/satgate) gives agents
budgets carved from a parent's, and [AP2](https://github.com/google-agentic-commerce/AP2) is
working out who keeps the total when a mandate is used in many places.

## About the commit history

The early history of this repository was rewritten with a script that made one commit per file
and set the dates. The log up to 1 September 2026 does not show how or when the work was done.
Commits after that are real. The script is in the history at `83ddddf`.

## Licence

Apache-2.0
