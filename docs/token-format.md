# What is in a token

A token is a [Biscuit](https://www.biscuitsec.org/): a stack of signed blocks. The gateway
signs the first. Whoever holds it can add one underneath, with no key and no network, and can
never take one away or change one. Every check in every block has to pass, so each new block
can only make it narrower.

This follows the [Agent Identity Protocol](https://arxiv.org/abs/2603.24775) where it can. The
parts that are ours are marked.

The examples below are made by `tests/test_docs.py`, which fails when they stop being what the
code writes.

## The first block: what a person signed

```
identity("aip:web:pocketchange.dev/principal");
max_depth(3);
purpose(hex:3257d15efd35b414a62c718ac295be6f2254b1b7a0d08d03e542b47b6dec8244);
approve_above(100000);
check if budget($b), $b <= 500000;
check if depth($d), $d <= 3;
check if time($t), $t <= 2027-01-01T18:00:00Z;
check if tool($t), ["cart", "delegate", "pay", "search"].contains($t);
check if payee($p), ["apex-traders", "northgate"].contains($p);
```

- Money is whole paise, always.
- `purpose` is the SHA-256 of the words the person used. The words stay with the gateway. If
  they no longer match, nothing is judged against them. (ours)
- `approve_above` and the payee list are left out when nobody set them. (ours)
- Names of suppliers are folded to one spelling: lower case, one dash between words, nothing
  invisible.
- The key id of the signing key travels outside the signed part. It is used to pick a key and
  for nothing else.

## Every later block: one delegation

```
delegate("aip:web:pocketchange.dev/payer/apex");
context("the part for apex");
check if tool($t), ["pay"].contains($t);
check if budget($b), $b <= 60000;
check if payee($p), ["apex-traders"].contains($p);
check if time($t), $t <= 2027-01-01T17:00:00Z;
check if proven(2, hex:95750a876d1a2689e3888eeb09962d73112f1cf37fec64f5c5ef74d8ff630cd0);
```

- `delegate` is who it is for. It is a claim by whoever added the block. `aip:` names have one
  spelling, and nobody may use the name in the first block. Anything else is a label.
- `context` is why, and may not be empty.
- The payee, time and `proven` lines are left out when they say nothing new.
- The budget is checked twice. Here against one payment, and in the ledger as a running total
  under this block's id, which nobody can choose.
- Whoever holds `delegate` may not pay. That is the gateway's rule, not the token's: a token
  that can hand out `pay` could always use it, so there is no way to write the rule down here.

## Made out to a key (ours)

`check if proven(2, hex:...)` says block 2 is for whoever has the private half of that
Ed25519 key. The number is the block's own place in the stack. From then on:

- The next block counts only if that key signed it, as a Biscuit third-party block.
- Using the token needs one last block, signed by the same key, for exactly one request.
- A verifier that has never heard of `proven` has nothing to satisfy the check with, and
  refuses the token. It does not fall back to letting anybody use it.

## The last block: one signed request (ours)

```
request(hex:eb488ad2182d0e991d71424cd005523f0131cb8fc9b9c631f5256e5b288fc46e, 2027-01-01T16:30:00Z, hex:000102030405060708090a0b0c0d0e0f);
check if request_sha256(hex:eb488ad2182d0e991d71424cd005523f0131cb8fc9b9c631f5256e5b288fc46e);
```

The first value is the SHA-256 of

```
pocketchange/request/v1\n{"body":{...},"tool":"pay"}
```

where `\n` is one newline and the rest is the request in the form of
[RFC 8785](https://www.rfc-editor.org/rfc/rfc8785): keys in UTF-16 order, no spaces, only
whole numbers up to 2^53 - 1. `body` is the JSON that is sent, without `aip_token`. For
`GET /mandates/{id}` the tool is `balance` and the body is `{"mandate_id": "..."}`.

To check your own implementation: this request

```json
{"amount_paise": 5000, "cart": {"b": 1, "a": [1, "₹"]}, "context": "x", "€": true}
```

for the tool `pay` gives the digest in the example above.

The second value is when it was signed. It is good from 30 seconds before to 120 seconds after,
by the gateway's clock. The third is 16 random bytes: a request with the same ones is refused
the second time. Nothing can be added after this block.

In Python:

```python
from pocketchange import holder

raw = holder.signed(token, my_key, root=gateway_key, tool="pay", body=payment)
httpx.post(f"{url}/pay", json=payment, headers={"X-AIP-Token": raw})
```

`holder.delegate(...)` adds a delegation the same way. The gateway's public key is `root_key`
in `GET /status`. Take it from somewhere you trust, once.

## How it is read

1. The signatures, against the key its id names. Any other spelling of the same token is refused.
2. Every block, as text, against the patterns of the lines above. A block with anything else in
   it is refused before any of it is evaluated. An agent can add any Datalog it likes, and one
   1,700-character token kept the library busy for nine seconds.
3. Ids: 64 bytes, Ed25519 only. The other kind of signature the library takes has two valid
   forms, so one block could have two ids, and an id is what a budget is counted under.
4. Who may add what: a block without `delegate` cannot have one under it, and a block made out
   to a key cannot have one that the key did not sign.
5. Whether anything in it was withdrawn, and whether every agent named in it is in service.
6. The checks themselves, with 250 ms to work them out. Running out of time is 503, not a no.

## How it travels

`X-AIP-Token: <token>`, or `Authorization: AIP <token>`, or `aip_token` in the body. At most
16,384 characters. A mandate is about 700 to 900, and each delegation adds 300 to 500, or 600 when it
is signed.

## Differences from AIP

The current draft ([draft-prakash-aip-02](https://www.ietf.org/archive/id/draft-prakash-aip-02.txt))
carries the cap as a `budget_ceiling` fact and forbids checks on `budget`. This code is from
before that and still writes a check. Tokens from one will not be read by the other. Lining
them up changes every token, so it waits for the draft to settle.
