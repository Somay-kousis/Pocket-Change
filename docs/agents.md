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

Claude, and most others. Install the extra (`pip install 'pocketchange[mcp]'`) and add this to
the client's list of servers:

```json
{
  "mcpServers": {
    "pocket-change": {
      "command": "pocketchange",
      "args": ["mcp"],
      "env": {"POCKETCHANGE_TOKEN_FILE": "/full/path/to/studio.token"}
    }
  }
}
```

It gets two tools, `pay` and `what_is_left`. The token stays in that process. The model never
sees it, so it cannot repeat it to anybody.

## Python

```python
from pocketchange.client import Purse

purse = Purse("http://localhost:8080", open("studio.token").read().strip())
done = purse.pay(45_000, {"A4 paper": 3}, to="Apex Traders", why="three reams for the studio")
```

Money is in paise: `45_000` is ₹450. `done.status` is one of four things, and an agent should do
something different about each:

| | What happened | What to do |
|---|---|---|
| `paid` | There is an order. `done.again` says it was last time's | Go on |
| `refused` | The same request gets the same answer | Ask for something else, or stop |
| `waiting` | A person has to look at it | Say so, and leave it alone |
| `not_known` | It may have been paid | Send exactly the same again. It is not paid twice |

## Anything else

One HTTP request. The body is what is paid, and the header is the token:

```bash
curl localhost:8080/pay -H "X-AIP-Token: $(cat studio.token)" -H "Content-Type: application/json" \
  -d '{"amount_paise": 45000, "cart": {"A4 paper": 3}, "counterparty": "Apex Traders", "context": "three reams"}'
```

200 is paid, 202 is waiting for a person, 504 is not known, and the rest is refused, with the
reason in `detail.denied`.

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
