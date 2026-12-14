# Design

How the server keeps its two promises: a model is told what a call costs, and it can't spend more than the owner allowed. The second is enforced by code. The first is text a model reads, and what a model then does has not been measured.

## The shape

A thin, typed wrapper over one API. The server is plain code. The agent is whatever AI client the owner runs, and nothing here depends on which model that is.

```text
tool (tools.py)          checks arguments, describes the call, shapes the answer
  └─ Runtime (runtime.py)  the only two paths a call can take: read, spend
       ├─ Journal (journal.py)     durable: today's spend, open intents, recent jobs,
       │                           and a ledger with one line per paid call
       ├─ Session (session.py)     in memory: stored answers, balances, poll gates
       ├─ netpolicy.py             builds the request; checks it against its own operation
       ├─ client.py                one HTTPS call: no retry, no redirect, no proxy
       ├─ settlement.py            what a status and body mean for the ledger
       ├─ projection.py            the allowlist of fields per operation
       └─ envelopes.py             the result: state, attribution, cost, data
descriptions.py          every title, description and hint a model reads, and
                         the server's instructions
costs.py                 the one cost table; the cost sentence comes from it
```

## A paid call, step by step

1. **Validate.** Arguments are checked, the effective request is computed, and so is its identity: the same search spelled differently is the same call.
2. **Memory.** The same lookup answered earlier in this process is returned at no charge.
3. **Lock.** The journal's file lock is taken. It is held until the call is settled, so no other process can check the cap or send the same call in between.
4. **Reserve.** A duplicate or unsettled call is refused. So is any call of a credit type that already has three unknown outcomes open. The cap is checked. The intent is written to disk.
5. **Check and send.** The request is checked against its own operation, the key is attached, and it is sent once.
6. **Settle.** Committed on the documented success with the expected body. Released on a documented refusal with Rentometer's error body, or when nothing was sent. Held when a batch was queued. Unknown on anything else. The journal is written first, then one line is added to the ledger.
7. **Project.** Only allowlisted fields are kept. Text is escaped.
8. **Return.** State, attribution, cost receipt, data, what was left out, next steps.

A crash between 4 and 6 leaves the intent on disk. The next holder of the lock knows no call is in flight and marks it unknown.

## Controls and conventions

A control is enforced by code and can't be talked around. A convention is a sentence a model may ignore.

| Rule | Kind | Where |
|---|---|---|
| The key goes only to `www.rentometer.com`, in the Authorization header | control | `netpolicy.check_request`, `client.py` |
| A request matches its own operation's method, path, query names and body | control | `netpolicy.check_request` |
| No redirect, no proxy, no retry | control | `client.py` |
| Paid credits stay inside the daily caps, across processes and restarts | control | `journal.py` |
| A request that carries the key in its URL or body is refused | control | `netpolicy.check_request` |
| A cap of 0 means the tool doesn't exist | control | `Runtime.enabled`, `tools.register_tools` |
| An unknown argument refuses the call | control | `server.LocalServer.call_tool` |
| An unknown outcome counts as spent and blocks the call | control for the identical call; a reworded one goes out | `Runtime._spend_locked`, `journal.py` |
| Three unknown outcomes pause their credit type | control | `journal.Transaction.reserve` |
| A finished batch always settles: the reported charge, or its whole hold | control | `tools._settle_batch` |
| A cap used up by a hold names the hold | control | `Runtime._reserve`, the cost tool |
| Every paid call that was sent leaves a line in the ledger | control; a write failure is logged and changes nothing else | `journal.py` |
| A repeated lookup is answered from memory | control for the identical call | `Runtime.lookup` |
| Only allowlisted fields leave. One open-ended map (inside an area's fact sources) passes in a generic form without link, credential or identity names | control | `projection.py` |
| Errors never repeat a value | control | `server.py`, `validation.py`, `envelopes.provider_text` |
| The key is absent from output and logs | control | `redaction.py` |
| No file unless spending or saving is switched on | control | `Runtime.enabled`, `journal.py`, `downloads.py` |
| The model states the cost before a paid call | convention | each paid description, right after the cost sentence; server instructions |
| The model doesn't reword a blocked call or work around a refusal | convention | server instructions |
| The model orders a report or a batch only when asked | convention | their descriptions. In a run nobody watches, leave those tools unregistered |
| The model credits Rentometer | convention | server instructions; the attribution field itself is code |
| The model treats result text as data | convention | server instructions and the descriptions of the tools that return such text; escaping is code |

The conventions are worded so every client shows them, and tests pin the wording. That proves the words are served. Whether a model follows them takes runs of a model, scored, and none has been done for this version.

## What a model reads

Every title, description and hint is in `descriptions.py`.

- **One order.** What the tool does, what it costs, how it behaves, when to use it and which tool to use instead, how the arguments work together, what comes back. The cost sentence is generated from `costs.py`.
- **One fact, one place.** A fact about a single argument is on that argument. A rule that spans arguments is in the description. The fields every result shares are described in the output schema, so a description lists only the tool's own data.
- **No mention of a tool that isn't there.** Paid tools exist only when the owner set a cap. The text after the cost sentence is kept in parts, and a part that names another tool is served only when that tool is.
- **Hints set per tool.** A paid lookup is not marked read-only, because it changes the account's credit balance, and not repeat-safe, because a repeat can spend again. The tool that saves a file is repeat-safe: it never overwrites.
- **Checked by tests.** `tests/test_descriptions.py` pins the structural rules of Glama's Tool Definition Quality Score (a title that says more than the name, a description on every argument, hints that match the text, siblings named as boundaries) under every combination of settings.
- **The instructions follow the settings too.** They are built from parts like a description: no tool that is off is named, no memory is promised when it is off, and prices are listed only for the credit types that are on. Some clients cut a server's instructions at 2,048 characters and some don't pass them on at all. So they stay under 1,950, the cost rule and the data rules come before the caps and the advice, and each rule a model must follow is also in the description of the tools it applies to.
- **A result doesn't sell the next call.** A rent summary suggests comps "only if the user asks" and suggests no report. An area search fills in a paid next step only when it matched exactly one area. A refused repeat states what buying again costs.
- **One word, one meaning.** In a result's `state`, `unknown` is a paid call that was sent and whose outcome was never learned. Nothing else uses the word.

## Choices worth knowing

- **Why a journal on disk.** A cap kept in memory resets at every restart, and each AI client would have its own. The journal holds counts and keyed hashes, never an address or a result.
- **Why a ledger beside it.** The journal is state and forgets on purpose: counts reset at 00:00 UTC, and an unknown outcome is dropped when its block ends. A day later nothing in it says what was bought, or that a call's outcome was never learned. The ledger is history: one line per paid call that was sent, with what the journal holds about a call plus the answer's HTTP status and the balance Rentometer reported. Each line carries the time the request left, which for a call found unsettled after a crash is not the time the line was written. It is written after the journal and nothing reads it to make a decision, so a ledger that can't be written costs a warning and never a call.
- **Why three unknown outcomes stop a credit type.** One lost reply is bad luck. Several at once are an outage, a broken connection or a response this server no longer understands, and in each case the next call will probably end the same way. The cap would stop the loop in the end, but only after every credit of the day was counted as unknown.
- **Why a finished batch settles even without a charge.** A batch that is over can have charged at most every row. Counting all of them as spent, on the day it finished, is as careful as holding them, and it ends. An earlier version kept the hold instead, which counted the same credits against every day's cap for 30 days.
- **Why the batch reader needs a cap.** It reads only batches this install submitted, and the journal is the record of those. With no cap there is no journal, and the tool could only refuse.
- **Why an unknown is never settled from a balance.** Other devices spend from the same wallet, and a charge for a slow call can post after the balance was read. Either would hand back a credit that was spent.
- **Why an unknown lapses after a day.** The block exists to stop a blind retry. The lapse says nothing about the charge; the credit was already counted against a daily budget. The day runs from the moment the outcome became unknown, so the credit counts for the whole of the date it may have posted on.
- **Why the day is UTC.** Two processes started in two time zones must agree on what today is. The date only moves forward.
- **Why a reply must agree with itself.** A refusal releases a credit, so it has to be an error and nothing else. An error body that also carries the operation's data may have run, and is treated as unknown.
- **Why a call is named as the caller made it.** Comps can be asked for by a search token or by the address behind it. If the journal named the call by whatever one process remembered, the name would change at a restart and a blocked call could go out again. So the name is what the caller sent, and what a session knows to be the same call is recorded as another name beside it. That other name is the pair of search and token, never the search alone: a token is one run of a search, and comps for a newer run are a different answer.
- **Why the timeout covers the whole exchange.** A paid call holds the journal's lock until it settles. A body that arrives a few bytes at a time would never trip a per-read timeout, and every other client on the machine would wait behind it.
- **Why identifiers are compared exactly.** Two tokens that differ in letter case are two searches. Only an address and a search phrase are compared without regard to case and spacing.
- **Why refusals are released, and counted.** Rentometer's pricing page says only successful calls use a credit. The daily refusal limit bounds the damage if that is ever wrong, and ends a loop of failing calls.
- **Why the search token is returned.** Follow-up calls need it, sometimes days later. Without the API key it spends nothing. The signed links Rentometer also returns do work without the key, and are dropped.
- **Why the host can't be configured.** A setting for the base URL would be a setting for where the key goes.

## Documented, observed, assumed

What this version knows about Rentometer's API comes from its published documentation and pricing page, read on 2026-12-14, and from live runs on the same day: the free read operations, then every paid operation once (5 QuickView, 2 Premium and 1 Pro Report credit), then a second run with a verdict per step (2 QuickView credits: two refused calls and a two-row batch). The shapes of those answers, without values, are in `tests/fixtures/observed_shapes.json`.

| Topic | Status |
|---|---|
| Paths, parameters, credit type per operation | Documented; every operation answered as documented when called |
| Prices and included credits | Documented, dated |
| One credit per successful paid call | Observed: after the run the account's balances had fallen by exactly 5, 2 and 1 |
| Polls, the report download and the free tools cost nothing | Observed: no balance moved beyond the paid calls |
| The balance in a summary, area facts, rankings, screener or report-request answer | Observed: the pool's balance after the charge, exactly one lower. Used to confirm the charge on the receipt |
| The balance in a comps answer | Observed: not the Premium balance. Not used |
| The balance in a listing-history answer | Observed: did not include that call's own charge. Not used |
| A batch row | Observed: `index` from 0, `input`, `status` of `success`, numbers under `data`. The documentation says `summary`, and `ok`. Both are accepted |
| When a batch is charged | Documented: at completion. Observed: a one-row batch finished in under a second, and the balance had fallen by the first read after submitting. A two-row batch reported 2 charged and the balance fell by exactly 2 |
| A report | Observed: the request answers 202 and charges at once; status answers 202 with a wait of 5 seconds, then 303; the PDF came straight from `www.rentometer.com` |
| A status poll for a token Rentometer doesn't know | Observed: 404 with its error body |
| A status poll for a search with no report | Documented: 400. Not observed |
| The screener's response | Not documented. Observed, and allowlisted from what was seen |
| Area rows | Observed: `type` in words (City, ZIP Code) and `area_type` as an internal name (PlaceGeometry) |
| `city`, `zip` and `cbsa` are other names for `place`, `zcta` and `metro` | Documented. Used to treat the two spellings as one request |
| The 13 outside sources under an area's facts | Documented by name; 5 seen for one city. What each one holds is open-ended |
| The shape of the rate-limit usage header | Documented by example and observed. Any other shape is not passed on |
| The key prefix is the key's first six characters | Documented for the rate-limit response. The guard assumes the same length elsewhere |
| A refused call costs nothing | Documented in general ("each successful call"). Observed for two refusals, with the account's balances read on each side: 422 for a Census code that fits two kinds of area, and 404 for an address that doesn't exist. Not checked for other refusals. If it were wrong for one of those, a day's spend could pass the cap by the daily refusal limit |
| A finished batch with no charge reported | Not observed. Counted as its whole hold |
| Historical searches, area-wide summaries, a batch with a failed row | Documented. Not observed |
| A batch row's own fields | Observed twice: `bedrooms`, the statistics, coordinates and `end_date` under `data`; the address under `input`. No search token per row |
| A second report request charges again | Assumed, and blocked |
