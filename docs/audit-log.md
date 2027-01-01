# The audit log

Every decision is written down: paid, refused, asked, and not known yet. This is what is kept,
and how to check it without asking the gateway.

## An entry

One line of JSON per decision, keys in order, ASCII, no spaces:

```json
{"actor":"aip:web:pocketchange.dev/payer/apex","amount_paise":45000,"at":"2027-01-01T14:13:56.880175+00:00","context":"three reams","decision":"allowed","detail":{"order_id":"order_1","payee":"apex traders"},"entry_hash":"9f8f4fcf...","mandate_id":"m1","prev_hash":"00000000...","reason":"paid","seq":0,"tool":"pay"}
```

- `decision` is `allowed`, `denied`, `escalated` (a person was asked) or `unsettled` (the rail
  was asked and has not answered).
- `actor` is the name in the token that was used. `detail.path` is everybody it was handed
  through. Names are claims, and the ones before the last were written by somebody else.
- `detail.monitor_ran` says whether a model judged a payment, and `detail.monitor` what it said
  or why it said nothing.
- `prev_hash` is the hash of the entry before, and `entry_hash` of this one without that field.

A cart, a reason and a supplier's name can be personal data. They are in here in plain text, and
an entry cannot be taken out without breaking the log.

## The head

A chain of hashes has a blind spot. Nothing follows the newest entry, so cutting off the end
breaks nothing, and whoever can write the file can recompute all of it. So the lines are also
the leaves of a tree, the one from [RFC 6962](https://www.rfc-editor.org/rfc/rfc6962), and after
every entry its root is signed with a key that is used for nothing else:

```
pocketchange.example/audit/demo
1
OcpF3++pm4BSZmCSRioaUwh64wxebeewzBXidRkHgKw=

— pocketchange.example/audit/demo QLLDI0G/yYhh8gCWTUp3E7Rbt26WfTJMkm71NXlwa97zoV3TqZRKskkC3CPr6cbv2SIm/OCbYvkf/qqAx8IVlojMCAA=
```

The name of the log, how many entries, one hash over all of them, a signature. This is a
[C2SP checkpoint](https://c2sp.org/tlog-checkpoint), so other programs can read it too.

**Every receipt carries the head with that payment in it.** Whoever keeps their receipts can
later show that a log without that payment is not the log they were given.

## Checking it

```bash
pocketchange audit-save log.jsonl head.txt
pocketchange audit-verify log.jsonl head.txt --key "<the public key>" --since old-head.txt
```

The second command talks to nobody. It is `pocketchange/audit_verify.py`, which imports the
standard library and one signature check, and can be copied out and read in ten minutes.

| What was done to the log | Caught by |
|---|---|
| A line changed, added, moved or taken out | the head |
| The newest lines cut off, and the newest head shown | the head |
| The newest lines cut off, and an older head shown | `--since`, with a head you kept |
| Everything rewritten and signed again with the real key | `--since`, with a head you kept |

The last two are why a head has to live somewhere the gateway's owner cannot reach. Keep the
receipts, or fetch `GET /audit/checkpoint` from another machine every hour. It is open to
anybody, and says nothing but a count and a hash.

The public key is `audit_key` in `GET /status`. A key you got from the gateway you are checking
proves little. Write it down once, early.

## When it does not add up

The gateway reads its log when it starts, checks it against the stored head, and does not start
if they disagree. Two gateways on one store would each keep their own idea of the last entry:
the second to write is stopped. A log signed with a new key gets an entry that says so, and
names the old one.

Nothing is paid when the log cannot be written. A payment that already went out when it broke
is written down as soon as it works again, marked `recovered`.
