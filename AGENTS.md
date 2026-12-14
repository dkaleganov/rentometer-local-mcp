# Working in this repo

A local MCP server for the Rentometer API. Its two jobs are to tell a model what each call costs and to keep it from spending more than the owner allowed. Read [docs/design.md](docs/design.md) before changing anything under `src/`.

## Test

```bash
uv sync --frozen --group dev
```

```bash
uv run pytest -q
```

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy --strict src
```

The suite needs no key and no network: a fixture fails any test that opens a socket.

## Rules

- **One path to spend.** A paid call goes through `Runtime.spend`. Don't call the HTTP client or the journal from a tool.
- **One cost table.** A price or a credit type changes in `costs.py` and nowhere else. Tests compare the descriptions, the cost tool and the README against it.
- **One place for tool text.** Titles, descriptions, hints and the server's instructions live in `descriptions.py`, in the order its docstring gives. A fact about one argument goes on that argument; a rule that spans arguments goes in the description, once. A part that names another tool stands alone, so it can be left out when that tool is switched off. `tests/test_descriptions.py` pins the rules.
- **One route per request.** Every request is built by `netpolicy.build_request` and checked by `netpolicy.check_request` against its own operation. Don't add a setting for the host.
- **Allowlists, not denylists.** A new response field reaches a result only by being added to that operation's spec in `projection.py`. One documented open-ended map (inside an area's fact sources) uses the generic safe form, which drops link, credential and identity names. Don't add a second.
- **Trust a live answer over the documentation.** `tests/fixtures/observed_shapes.json` holds the shape of real answers, with no values. When Rentometer's documentation and a live answer disagree, the spec accepts both and a test in `tests/test_live_shapes.py` pins what was seen.
- **A call is named as the caller made it.** The journal's name for a call must not depend on what one process happens to remember. What a session knows to be the same call goes in as another name (`also`), never as a replacement.
- **No retries.** Not on a timeout, not on a 5xx, not "just once".
- **A rule a model must follow goes where every client shows it.** Not every client passes on the instructions, and some cut them. A rule about money or about untrusted text goes in the description of each tool it applies to, and near the top of the instructions. `tests/test_model_facing.py` pins both, and the sentences that carry a money fact.
- **A result doesn't sell the next call.** A suggested next step that costs a credit is worded as a condition ("only if the user asks"), and is offered only when its arguments are certain.
- **"unknown" means one thing:** a paid call was sent and its outcome was never learned. Don't use the word for anything else in a result.
- **The journal decides, the ledger records.** A settlement writes the journal first and the ledger after it. Nothing reads the ledger to decide whether a call may go out.
- **Errors never repeat a value.** Name the argument and the rule.
- **Fake data only.** Fixtures use made-up addresses, tokens and keys. Never commit a real key, a real address or a captured Rentometer response.
- **No Rentometer documentation text.** Write descriptions in your own words. Field names and paths are facts about an interface; their prose is theirs.
- **State what you know.** Say whether Rentometer documents a behaviour, whether it was observed live, or that it's an assumption.
- **Prove a control fires.** A new safety behaviour gets a test that was seen to fail without it.
- Run `gitleaks git --no-banner --redact` and `gitleaks dir --no-banner --redact` before you push.
