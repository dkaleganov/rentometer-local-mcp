# Changelog

## 0.1.0 (2026-12-14)

First version.

- 17 tools: 1 local cost tool and 16 remote tools, one for each reachable method and path of the Rentometer API.
- Every tool description states what the tool does, then its cost. `quote_only` prices an exact call without sending it. Every result carries a cost receipt.
- Tool definitions follow one order and are checked by tests: a title that says more than the name, a description on every argument and result field, hints that match the text, and no mention of a tool that is switched off.
- Daily caps per credit type, off by default, kept in a spend journal on disk so they hold across restarts and across AI clients.
- No retries. Unknown outcomes are counted as spent and blocked, and three of them pause a credit type. Repeated lookups are answered from memory.
- A ledger with one line per paid call, and a cost tool that names what is holding a cap and sums the last 7 days.
- Server instructions built from the owner's settings and kept under 2,000 characters, with the cost and data rules first.
- Per-operation response allowlists; signed links, account identity and the key prefix never leave the server.
- Report saving behind its own owner setting.
- Every operation checked against live answers on 2026-12-14. Where the API and its documentation differ, the server follows the API.
- Prices as published by Rentometer on 2026-12-14.
