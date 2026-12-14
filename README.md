# rentometer-local-mcp

<!-- mcp-name: io.github.dkaleganov/rentometer-local-mcp -->

[![dkaleganov/rentometer-local-mcp MCP server](https://glama.ai/mcp/servers/dkaleganov/rentometer-local-mcp/badges/score.svg)](https://glama.ai/mcp/servers/dkaleganov/rentometer-local-mcp)

An unofficial, local [MCP](https://modelcontextprotocol.io) server for the [Rentometer API](https://www.rentometer.com/developers/api_docs). It lets an AI client such as Claude or Codex look up rent statistics, comparable listings and market data with your own Rentometer API key, tells the model what every call costs before it makes one, and stops spending at a daily cap you set.

**Unofficial.** This project is not affiliated with, endorsed by or supported by Rentometer, Inc. "Rentometer" is a trademark of Rentometer, Inc., used here only to say which API this software talks to. You need your own Rentometer account, and [Rentometer's terms](https://www.rentometer.com/terms-of-use) govern your use of its API and data.

The name says what this is: a server you run locally with your own key. It leaves the plain name free for a server of Rentometer's own.

## Who it's for

- You have a Rentometer Pro subscription with API access and want to ask an AI assistant "what should this house rent for" without copying numbers by hand.
- You want every tool to state its price to the assistant, and to ask it to tell you before it spends.
- You want a limit on what a looping or confused agent can spend, enforced in code on your machine and not in a prompt.

## What you get

- **17 tools** covering every operation Rentometer documents: rent summaries, comparable listings, listing history, batches, Pro Reports, Atlas market data, account status. Seven are free and always on. The rest stay off until you set a cap.
- **Cost in every description.** Each tool says what it does, then what it costs in credits and in dollars. A paid tool then asks the model to say that cost to you before it calls. `rentometer_get_costs` lists them all with today's budget, and any paid tool takes `quote_only=true` to price a call without sending it.
- **Descriptions written for the model that reads them.** Each one follows the same order: what the tool does, what it costs, how it behaves, when to use it and which tool to use instead, how the arguments work together, what comes back. Every argument and every result field is described. A description names another tool only when your settings have that tool switched on.
- **A receipt on every result**: credits charged, how the server knows, what is left today, and the wallet balance Rentometer last reported.
- **Daily caps enforced in code.** Spend is recorded on disk before a request leaves, so the cap holds across restarts and across every AI client on the machine.
- **No paying twice for the same call.** The same lookup, spelled the same way, is answered from memory. Nothing is retried automatically. A call whose outcome is unknown is counted as spent and blocked.
- **A record of what was bought.** Every paid call that was sent leaves one line in a local ledger: when, which tool, which credit type, what became of it. No address and no result.
- **Privacy by default.** The key travels only in the `Authorization` header to `www.rentometer.com`. Signed links, your account email and user id never reach the model. No address or result is written to disk.

## Requirements

- A Rentometer **Pro** subscription with API access, and an API key from your Rentometer account settings.
- macOS or Linux. On Windows the free tools work; the paid tools and report saving need POSIX file locking and file calls, and are not registered.
- Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/).

## Quickstart

### From PyPI, without a clone

Register it with your MCP client. For Claude Code:

```bash
claude mcp add rentometer-local --env RENTOMETER_API_KEY=your-key --env RENTOMETER_DAILY_QUICKVIEW_CREDITS=5 --env RENTOMETER_DAILY_PREMIUM_CREDITS=2 -- uvx rentometer-local-mcp@0.1.0
```

For a client that takes JSON:

```json
{
  "mcpServers": {
    "rentometer-local": {
      "command": "uvx",
      "args": ["rentometer-local-mcp@0.1.0"],
      "env": {
        "RENTOMETER_API_KEY": "your-key",
        "RENTOMETER_DAILY_QUICKVIEW_CREDITS": "5",
        "RENTOMETER_DAILY_PREMIUM_CREDITS": "2"
      }
    }
  }
}
```

The version is pinned on purpose: a new release reaches you when you change the number, not before. `uvx` resolves this package's own dependencies when it first installs it. For the locked and hashed set, use a clone.

### From a clone, with locked dependencies

```bash
git clone https://github.com/dkaleganov/rentometer-local-mcp.git
```

```bash
cd rentometer-local-mcp && uv sync --frozen
```

Then register the clone's own command in place of `uvx rentometer-local-mcp@0.1.0`. For Claude Code:

```bash
claude mcp add rentometer-local --env RENTOMETER_API_KEY=your-key --env RENTOMETER_DAILY_QUICKVIEW_CREDITS=5 --env RENTOMETER_DAILY_PREMIUM_CREDITS=2 -- /absolute/path/to/rentometer-local-mcp/.venv/bin/rentometer-local-mcp
```

In a JSON config, `command` is that path and there are no `args`.

### Keep the key out of the config

A key in a config file is a key on disk in plain text. If you use a secret manager, start the server through it so the key exists only in the server's environment. With the 1Password CLI, for example, the command becomes `op run --env-file=/path/to/rentometer.env -- uvx rentometer-local-mcp@0.1.0`, where the env file holds an `op://` reference in place of the key.

### First questions

Ask your assistant something like:

- "What does Rentometer cost per call, and what's my budget today?"
- "What should a 3-bedroom house at 100 Example Avenue, Springfield, IL rent for?"
- "Show me the comps behind that number."

With no caps set, the server starts with seven free tools only. That is deliberate: nothing can spend a credit until you say how many.

## Tools and what they cost

Credits are Rentometer's. Dollar figures are the price of one credit in Rentometer's add-on packs on 2026-12-14, cheapest pack to dearest; see [Prices](#prices).

| Tool | What it does | Cost per call |
|---|---|---|
| `rentometer_get_costs` | Every tool's cost, your caps, today's spend. Answered locally | Free |
| `rentometer_get_account` | Plan, tier and the three credit balances | Free |
| `rentometer_get_rate_limit` | Minute, hour and day request windows | Free |
| `rentometer_list_release_notes` | Rentometer's product updates | Free |
| `rentometer_search_areas` | Place name, ZIP or Census code to Atlas area slugs | Free |
| `rentometer_list_area_metrics` | The metrics the Atlas can rank and screen by | Free |
| `rentometer_get_batch` | Status and results of a batch this server submitted | Free |
| `rentometer_get_pro_report_status` | Whether a report is queued, ready or was never requested | Free |
| `rentometer_get_rent_summary` | Median, mean, percentiles and sample size for an address, a point or an area | 1 QuickView, about $0.05 to $0.10 |
| `rentometer_get_area_facts` | Rent breakdown plus demographics, fair market rents, jobs, permits and risk for one area | 1 QuickView |
| `rentometer_rank_areas` | Areas of a type ranked by one metric | 1 QuickView per request |
| `rentometer_screen_areas` | Areas whose metrics all fall in given ranges | 1 QuickView per request |
| `rentometer_submit_batch` | Queues several properties for analysis | 1 QuickView per property |
| `rentometer_list_nearby_comps` | Up to 25 comparable listings | 1 Premium, about $0.12 to $0.40 |
| `rentometer_get_property_rents` | Listing history for one exact address. Often empty, and still charged | 1 Premium |
| `rentometer_request_pro_report` | Queues a PDF report for an earlier search | 1 Pro Report, about $0.50 to $2.90 |
| `rentometer_save_pro_report` | Saves a ready report's PDF to a folder you chose | Free |

Rentometer documents 17 API operations. This server reaches 16 method and path pairs, one per remote tool. The one left out is the GET form of the Atlas screener, which Rentometer's documentation describes as identical to the POST form this server uses.

### Which tools are switched on

| You set | You get |
|---|---|
| Nothing | Seven free tools: costs, account, rate limit, release notes, area search, metric list, report status |
| Any daily cap above 0 | The batch reader, which is free. The spend journal is its record of which batches are yours |
| `RENTOMETER_DAILY_QUICKVIEW_CREDITS` above 0 | Rent summary, area facts, rankings, screener |
| That, plus `RENTOMETER_MAX_BATCH_SIZE` above 0 | Batch submission |
| `RENTOMETER_DAILY_PREMIUM_CREDITS` above 0 | Nearby comps, listing history |
| `RENTOMETER_DAILY_PRO_REPORT_CREDITS` above 0 | Report requests |
| `RENTOMETER_DOWNLOAD_DIR` | Report saving |

A tool that is switched off is not registered. A client can't see it and can't call it. `rentometer_get_costs` lists every tool that is off with the setting that switches it on.

## Prices

Read from [Rentometer's API pricing page](https://www.rentometer.com/rentometer-api-pricing) on **2026-12-14**. Rentometer can change them at any time; that page is the authority, and the figures in this server carry the same date.

| Credit | Used by | Included with Pro | Add-on packs | Per credit |
|---|---|---|---|---|
| QuickView | Rent summary, each batch property, area facts, rankings, screener | 500 a year, or 50 a month | $99 for 1,000 · $199 for 2,500 · $299 for 5,000 · $499 for 10,000 | $0.0499 to $0.099 |
| Premium | Nearby comps, listing history | 300 a year, or 30 a month | $99 for 250 · $249 for 1,000 · $899 for 5,000 · $1,499 for 12,500 | $0.1199 to $0.396 |
| Pro Report | Report request | 300 a year, or 30 a month | $29 for 10 · $99 for 100 · $199 for 250 · $899 for 1,500 · $1,499 for 3,000 | $0.4997 to $2.90 |

The dollar figure on a receipt is a replacement value: what the credit would cost to buy back in an add-on pack. Credits that came with your plan are already paid for, so the cash cost of a call can be zero. If you know your own price per credit, set `RENTOMETER_USD_PER_QUICKVIEW_CREDIT` and its siblings and the receipts use it.

## Settings

All settings are environment variables, read once when the server starts. Nothing here can be changed by a tool call.

| Variable | Default | What it does |
|---|---|---|
| `RENTOMETER_API_KEY` | none | Your key. Needed for any call to Rentometer |
| `RENTOMETER_DAILY_QUICKVIEW_CREDITS` | 0 | QuickView credits that may be spent per UTC day. 0 switches the tools off |
| `RENTOMETER_DAILY_PREMIUM_CREDITS` | 0 | The same, for Premium |
| `RENTOMETER_DAILY_PRO_REPORT_CREDITS` | 0 | The same, for Pro Report |
| `RENTOMETER_MAX_BATCH_SIZE` | 0 | Most properties in one batch, up to 1,000. 0 means no batch tool |
| `RENTOMETER_DOWNLOAD_DIR` | none | An existing folder where report PDFs may be saved |
| `RENTOMETER_STATE_DIR` | `~/.local/state/rentometer-local-mcp` | Where the spend journal and the ledger live |
| `RENTOMETER_CACHE_TTL_SECONDS` | 43200 | How long an identical lookup is answered from memory. 0 turns that off |
| `RENTOMETER_USD_PER_QUICKVIEW_CREDIT`, `..._PREMIUM_CREDIT`, `..._PRO_REPORT_CREDIT` | none | Your own price per credit |
| `RENTOMETER_TOOL_TAG` | none | An analytics label sent to Rentometer as its `tool` parameter |
| `RENTOMETER_TIMEOUT_SECONDS` | 30 | Seconds allowed for one whole exchange with Rentometer, 5 to 120 |
| `RENTOMETER_LOG_LEVEL` | `WARNING` | `INFO` adds one line per call to stderr |

A setting the server can't read stops it at startup, with a message that names the variable and never its value.

## How spending is limited

- **Caps are per UTC calendar day and per state folder.** Every copy of the server that uses the same state folder shares one count, whichever API key it holds. Each copy enforces the cap it was started with, so give them the same numbers: two clients with different caps can spend up to the larger one between them. A run that crosses 00:00 UTC gets two days' worth.
- **The intent is written before the request is sent.** A small journal file records the credits a call is about to spend. If the server dies mid-call, the next start finds the record and counts those credits as spent.
- **Nothing is retried.** A request goes out once.
- **An unknown outcome is counted and blocked.** If a paid request was sent and no usable answer came back, its credits count against the cap and the same call is refused, for 24 hours from the moment the outcome became unknown. A wallet balance is never used to hand a credit back: other devices spend from the same wallet, and a charge can post late.
- **Three unknown outcomes pause a credit type.** One is bad luck. Three at once mean the connection, Rentometer or an answer this server no longer understands. That credit type's paid tools then refuse before sending, until the oldest of the three stops counting. The refusal, a quote and `rentometer_get_costs` all say until when. Without this a loop could turn the whole daily cap into unknowns.
- **A repeat costs nothing.** The same lookup again is answered from memory for 12 hours. After a restart the result is gone from memory, and the server asks for `refresh=true` before buying it again. "The same" means spelled the same: see [Known limits](#known-limits).
- **A batch states its own price.** `expected_credits` must equal the number of rows. Its credits are held until a poll sees the batch finished, so poll a batch to its end. They then become what Rentometer says it charged, or the whole hold if it doesn't say. A batch nobody polls holds its credits for up to 30 days, and a cap refusal and `rentometer_get_costs` both name the batch that is holding them. The same batch can't be submitted twice within 24 hours, and a report can't be requested twice for one search token within 30 days. Both are remembered in the state folder.
- **Refusals are bounded.** Rentometer says only successful calls use a credit, so a refused call is released. That held for the two refusals checked live, an ambiguous Census code and an address that doesn't exist: no balance moved. It was not checked for every kind of refusal. In case it is ever untrue, and to end a loop of failing calls, a credit type stops for the day after too many refusals: 5, or twice its cap if that is more. If refusals were charged, a day's real spend could pass the cap by up to that number.
- **Every paid call leaves a line.** The journal forgets on purpose: counts reset each day and an unknown outcome stops counting after 24 hours. The ledger next to it doesn't. One line per paid call that was sent says when it left, which tool, which credit type, how many credits, what became of it and, when Rentometer reported one, the wallet balance after it. A call the server finds unsettled after a crash keeps the time it was sent, so it can be matched against Rentometer's own records. `rentometer_get_costs` sums the last 7 days.

These limits bound what this server spends. They don't see credits spent elsewhere: on the website, in another tool, on another machine.

## Before a run nobody watches

The caps are the control. A sentence in a description or in the instructions is a request to the model, and a model can skip a request. In a scheduled or headless run no person answers a prompt before a paid call, so set the run up so the caps and the tool list are enough:

1. **Give the job its own registration, on the same state folder.** Set the QuickView and Premium caps to what one run may spend, and to half that if the run can cross 00:00 UTC. Leave `RENTOMETER_DAILY_PRO_REPORT_CREDITS`, `RENTOMETER_MAX_BATCH_SIZE` and `RENTOMETER_DOWNLOAD_DIR` unset: a tool that isn't registered can't be called. The job's spend counts against your other clients on that folder, and theirs against it.
2. **Order reports and submit batches yourself**, in a session where your client asks before a paid call. A batch has to be polled to its end, or its credits stay held.
3. **Give the agent only this server.** No shell, no file-writing tool, no web or mail tool. Pre-approve only the tools the job needs, deny the rest, and set a turn limit. An agent that can edit the server's settings or delete the state folder can lift the cap.
4. **Keep the settings where the agent can't write**, and start the server from a clone installed with `uv sync --frozen`.
5. **Keep the record.** The ledger in the state folder has one line per paid call. Have the job end by calling `rentometer_get_costs` and putting the result in its report.
6. **Know the stop switch.** `chmod 000` on the state folder refuses every paid call that uses it, in every client, at once. `chmod 700` resumes with the counts intact. A batch or report already queued still finishes at Rentometer.
7. **After an unknown outcome**, call `rentometer_get_account` and compare the balance with the `wallet` figure on the last ledger line before it, then check the search history on rentometer.com. The server keeps counting the credit either way.
8. **Run it once while you watch.** The cap is per machine: a second machine with the same key has its own.

## Where your data goes

| Where | What | How long |
|---|---|---|
| Rentometer | Every request, including the addresses you ask about. Rentometer keeps searches on your account | Their policy |
| Your AI client and its model provider | Every tool result. A client may also keep transcripts and this server's log on disk | Their policy |
| Server memory | Recent results, for repeats | Until the server exits |
| The spend journal | Credit counts. For each paid call that is open or recent: a keyed hash, the tool, when it was sent, a batch id. No address, no result, no token, no key | Counts reset daily; job records 30 days. Deleting the folder clears it and resets the caps |
| The spend ledger, next to the journal | One line per paid call that was sent: when it left and when it settled, tool, credit type, credits, what became of it, HTTP status, the call's keyed hash, a batch id, the balance Rentometer reported. No address, no result, no token, no key | Until the file reaches 1 MB; then it is moved aside and one older file is kept. Delete the files to clear them |
| stderr | Warnings by default: each unknown outcome, and the first refusal at a cap or a pause each day. With `INFO`, one line per call: tool, route, duration. Never an argument or a result | Whatever your client does with server logs |
| The report folder | PDFs you asked to save | Until you delete them |

What the server removes before a result leaves: every `links` entry and any signed `auth_key` (they work without your API key), your account email and user id, the key's prefix, signing parameters on any URL, and any field Rentometer returns that the server doesn't have on its list for that operation. A result says how many fields were left out.

One part of the API has no fixed list of names, so no list can be kept for it: what each outside source holds inside an area's facts. The sources themselves are a fixed list. Inside a source the data passes in a generic form: plain names and values, to a fixed depth, minus any name that looks like a link, a credential or an identity. That check goes by name, so it can't be complete.

A request whose arguments contain your API key (pasted into an address by mistake, say) is refused before it is sent.

Text inside results, such as listing addresses and release notes, was written by other people. The server escapes control and invisible characters. It says to treat such text as data in its instructions, ahead of everything a client might cut, and in the description of each tool that returns listings, addresses or notes. It can't stop a model from being influenced by ordinary words, so review what an assistant does with other tools after reading a result.

## Using Rentometer's data

You are Rentometer's licensee, not this project. In particular, Rentometer's API terms ask you to:

- use your own key and subscription, and not share the key or run this for other people;
- credit Rentometer when you publish or present its numbers. Every result that carries Rentometer's data has the attribution line, and the server asks the model to keep it;
- not export, resell or redistribute its data in bulk, and not combine it with scraped Rentometer data.

This server holds no Rentometer documentation and no Rentometer data. It sends your requests to Rentometer's documented endpoints and returns the answers to you.

## Known limits

- **Checked against live answers on 2026-12-14: every operation, at least once.** One address, one area, one metric, a one-row and a two-row batch, one report, and two calls Rentometer refused. Each paid call charged exactly the documented credit. Polls, the report download, the free tools and both refused calls charged nothing. Not exercised live: historical searches (`end_date`), a rent summary for a whole area, a batch with a failed row, a report that fails, a report status for a search with no report, and the other kinds of refusal. Those follow the documentation. A field that differs from what the server expects shows up as dropped fields in `completeness`, or as an "unexpected answer".
- **Where the API and its documentation differ.** A batch row carries its numbers under `data` (the documentation says `summary`), a position called `index`, and the status `success`. The screener's answer is not documented at all; the server keeps the fields seen live. Area rows name their kind twice: `type` in words (City, ZIP Code) and `area_type` as Rentometer's internal name (PlaceGeometry), which is not a value the `area_type` arguments accept.
- **Wallet balance on a receipt.** A comps answer and a listing-history answer don't carry a usable balance, so the receipt after those calls shows none until Rentometer reports one again. `rentometer_get_account` always does.
- **Report download.** Rentometer served the PDF directly when checked. If it ever serves it from another host by redirect, the save tool refuses it and says so. Download the report from your Rentometer account in that case. The report folder must be on a disk that supports hard links, which is how a file is published without ever overwriting one; local disks do, some network and cloud-sync folders don't.
- **What a model does with all this is not measured.** The server states each cost and each rule where a model reads it, and tests pin that wording. No run of a model against these tools has been scored yet, so "the assistant picks the cheapest path and says the cost first" is what the text asks for, not a measured result. The caps don't depend on it.
- **Addresses.** "100 Main St" and "100 Main Street" are two lookups. Only Rentometer's geocoder knows they are one place. So the memory of answers, the block after an unknown outcome and the rule against a second batch all stop the identical call, and a reworded one goes out and is charged. A search token names one run of a search. Comps asked for by that token and by the address behind it are recognised as one call only while the server process that ran the summary is still running.
- **The state folder.** The caps trust the journal. Someone who can rename or delete that folder can reset them, at once and without a restart; so can anyone who can edit the server's settings. An agent with a shell on the same account can do both. See [Before a run nobody watches](#before-a-run-nobody-watches).
- **One report per search token, not per search.** A rent summary bought again with `refresh=true` returns a new token, and a report for that token is a new report and a new credit.
- **Pinned dependencies need a clone.** The lock file pins every dependency for a clone installed with `uv sync --frozen`. `uvx`, or any launcher that installs the package from PyPI, pins this package's version and resolves its dependencies' version ranges when it installs.
- **Caps count this server's spending only**, on this machine.
- **Polling limits and the rate-limit pause** are per server process.

## Development

```bash
uv sync --frozen --group dev
```

```bash
uv run pytest -q
```

```bash
uv run ruff check . && uv run mypy --strict src
```

The tests open no sockets and need no key. See [AGENTS.md](https://github.com/dkaleganov/rentometer-local-mcp/blob/v0.1.0/AGENTS.md) for the rules of the repo and [docs/design.md](https://github.com/dkaleganov/rentometer-local-mcp/blob/v0.1.0/docs/design.md) for how the controls fit together. Security reports: [SECURITY.md](https://github.com/dkaleganov/rentometer-local-mcp/blob/v0.1.0/SECURITY.md).

## License

MIT. See [LICENSE](https://github.com/dkaleganov/rentometer-local-mcp/blob/v0.1.0/LICENSE). The licence covers this software only. It grants no rights in Rentometer's API, data, documentation or name.
