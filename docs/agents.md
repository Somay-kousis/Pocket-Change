# Giving an agent some money

Start a gateway with `pocketchange serve`, then sign a limit. The token is printed by itself,
so it can go into a file:

```bash
pocketchange sign --rupees 2,000 --for "stationery for the studio in March" \
  --to "Apex Traders" --to "Northgate Supply" --ask-above 1,000 --hours 8 > studio.token
chmod 600 studio.token
```

`--for` is what every payment is compared with, so write it the way you would say it to a
person. `--to` is the list of suppliers that may be paid. Without it, anybody may be.

## An agent that speaks MCP

Claude, and most others. Install the extra in the checkout (`pip install -e ".[mcp]"`; the package
is not on PyPI, so take nothing by that name from there) and add this to the client's list of
servers:

```json
{
  "mcpServers": {
    "pocket-change": {
      "command": "/full/path/to/Pocket-Change/.venv/bin/pocketchange",
      "args": ["mcp"],
      "env": {"POCKETCHANGE_TOKEN_FILE": "/full/path/to/studio.token"}
    }
  }
}
```

It gets two tools, `pay` and `what_is_left`. The token stays in that process and
out of the conversation.

That holds for an agent that can only use its tools. One that can run commands or read files as
your user can read the token, and the operator's credential in `.keys/` as well, and sign itself
another limit. Then run the gateway as another user, in its container, or on another machine.

## Python

```python
from pocketchange.client import Purse

purse = Purse("http://localhost:8080", open("studio.token").read().strip())
done = purse.pay(45_000, {"A4 paper": 3}, to="Apex Traders", why="three reams for the studio")
```

Money is in paise: `45_000` is ₹450. `done.status` is one of five things, and an agent should do
something different about each:

| | What happened | What to do |
|---|---|---|
| `paid` | There is an order. `done.again` says it was last time's. `done.paid_paise` can be less than you asked for, when the judge thought less was right | Go on |
| `refused` | The same request gets the same answer | Ask for something else, or stop |
| `not_now` | Nothing was done. Everything is stopped, it is too busy, or it cannot be reached | Send the same again later |
| `waiting` | A person has to look at it | Say so, and leave it alone |
| `not_known` | It may have been paid | Send exactly the same again. It is not paid twice |

## Anything else

One HTTP request. The body is what is paid, and the header is the token:

```bash
curl localhost:8080/pay -H "X-AIP-Token: $(cat studio.token)" -H "Content-Type: application/json" \
  -d '{"amount_paise": 45000, "cart": {"A4 paper": 3}, "counterparty": "Apex Traders", "context": "three reams"}'
```

200 is paid, for `amount_paise`. 202 is waiting for a person, and so is a 409 whose `detail.status`
says `pending_approval`. 504 is not known. 429 and 503 are not now. A 422 is a request we could
not read, and `detail` is a list of what is wrong with it. The rest is refused, with the reason in
`detail.denied`.

To buy the same thing twice on purpose, send `"repurchase": true` with it. A person is asked. The
Python client and the MCP server do not offer that.

## So that a copy of the token is no use

Make a key pair where the agent runs, and sign the limit for its public half:

```bash
pocketchange keys new agent.key
pocketchange sign --rupees 2,000 --for "stationery" --key 5f0c...e2 > studio.token
```

Each request now has to be signed by `agent.key`. The Python client does it
(`Purse(url, token, key=read_key("agent.key"))`), and so does the MCP server
(`POCKETCHANGE_TOKEN_KEY_FILE`). In another language, see [the token format](token-format.md).

## Handing part of it on

An agent can give another one less than it has, without asking anybody:

```python
paper = purse.hand_on("aip:web:example.com/paper-buyer", 50_000, why="only the paper",
                      suppliers=("Apex Traders",))
```

What the other one spends comes out of this one's limit too.
