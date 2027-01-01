# Changelog

What is different for whoever uses it. Why is in [docs/decisions.md](docs/decisions.md).

## 1.0.0 (unreleased)

The first release. "Before" is what was on `main` at the end of 2026 and called itself 0.1.0.

### To look at before you upgrade

- Reading the audit, the queue or the suppliers needs the operator's credential. So does
  starting a run. It was all open.
- A demo token alone does not open the console any more. `POCKETCHANGE_PUBLIC_DEMO=1` does.
- A yes to a waiting payment has to carry the `digest` that was shown with it.
- A Firestore that is configured and does not answer stops the gateway. It used to go on in
  memory and say nothing.
- The image keeps its books and keys in `/data`, and the deploy script keeps the keys in
  Secret Manager. They were thrown away, so mandates signed before are void.
- On Firestore the record of who was paid begins again. The old one stays where it was, in
  `counterparties`.
- Only Razorpay keys that start with `rzp_test_` are taken. Before, only live ones were refused.
- `pip install` takes `gcp`, `agent`, `mcp` and `trace` as extras. Biscuit always comes with it.

### Paying

- A payment whose answer was lost is looked up, and not made twice. Its budget stays held
  until somebody knows.
- One hold covers a mandate and every budget handed out under it. Two first payments at once
  could pass a limit.
- Two suppliers of the same thing at the same price are both paid. They got one order.
- The ledger, the audit and everything waiting can live in one SQLite file, and survive a
  restart.
- A valid payment is no longer refused now and then on a busy machine.
- An agent that speaks MCP gets two tools, `pay` and `what_is_left`, and never sees its token.
- `pocketchange.client` pays from Python, and tells paid, refused, waiting and not known apart.

### Limits

- A token, a mandate or everything can be stopped at once.
- A mandate can name who may be paid, and from what amount a person is asked.
- A day's total to one supplier can need a person, over all mandates.
- A token can be made out to a key, and then a copy of it is no use.
- Whoever may hand a token on may not pay with it.
- The root key can be replaced without cancelling every mandate, or so that it does.
- A damaged key file stops the gateway. It used to be replaced with a new key.

### People

- The card shows who gets paid, what we know of them, what was authorised and what is left.
- A chat can be told when a payment waits for a person, with `POCKETCHANGE_NOTIFY_URL`.
- A no lasts. The same payment went through if it was sent again and the monitor liked it
  better.
- Each operator can have a credential of their own, and the audit says who decided.
- The console signs in with a cookie it cannot read. It kept the credential itself.
- The `pocketchange` command signs, approves, refuses and stops. What an agent wrote can no
  longer redraw the terminal it is shown in.

### The monitor

- No answer from it is written down as no answer. It was recorded as an approval.
- While it does not answer, a tenth of each mandate may be paid and the rest waits for a
  person.
- It is told which words are the agent's. The cart was shown to it as a fact.
- It is never the model that did the work. Without settings it used to be.

### Suppliers and agents

- A payment the gateway refuses does not count against the supplier it names. One a person refuses
  does.
- A supplier has one record however its name is spelled.
- The newest agent card is the one that counts, and a card can be withdrawn.
- Standing orders survive a restart.

### The record

- The audit is kept, signed, and can be checked without asking the gateway. Every receipt
  carries the head.
- The attack register says 3 defended, 6 partly and 1 open. It said 10 of 12, and had six of
  the definitions wrong.

### Installing it

- An installed wheel has all of itself in it. Most of the agents and `GET /facts` were missing.
- Every package is locked by hash, and every change is tested on Python 3.12 and 3.13.
