# Security

This server holds one secret, your Rentometer API key, and can spend one thing, your Rentometer credits. This page says what protects each, what doesn't, and how to report a problem.

## What is protected

**The API key**

- It is read from the environment at the moment a request needs it. It is never written to a file, a log, a result or the spend journal.
- It travels only as an `Authorization` header, only over HTTPS, only to `www.rentometer.com`. The legacy form that puts a key in the URL is never used.
- Each request is checked against the one operation the tool asked for (method, exact path, query names, body) before the key is attached. A request that fails the check never carried the key. A request whose URL or body contains the key itself is refused.
- Redirects are not followed. Proxy and certificate settings in the environment are ignored, so another program on the machine can't route the key through its own host by setting a variable.
- Every string that leaves the process passes a redactor that removes the key by value, bearer tokens by shape and signed query parameters by name. Field names pass it as well as values. The key's first six characters, which Rentometer reports as a prefix, are removed wherever they stand alone, and a field named after the key is dropped. Tracebacks print exception types and locations, never messages.

**Your credits**

- Paid tools are not registered until you set a daily cap for their credit type.
- The spend journal is written before a request is sent and locked for the whole call, so the cap holds across restarts and across several AI clients on one machine. A cap belongs to the state folder, not to a key.
- A request is built and checked before the journal reserves anything, so a call that was never sent is never counted.
- Nothing is retried. An unknown outcome counts as spent and blocks the same call for 24 hours. No tool argument, no restart and no wallet balance overrides that. "The same call" is the request as the caller made it: an address spelled another way is another call, and it goes out. Comps asked for by a search token and by the address behind it are tied together only while the server process that ran that search is running.
- While three calls of one credit type have unknown outcomes, that type's paid tools refuse before sending. An outage or a changed response can't turn the whole daily cap into unknowns.
- A response settles a call only when its status and its body agree. An error that also carries data, or a success that also carries an error, is treated as unknown.
- A refused call is released, and refusals are themselves limited per day. Rentometer's pricing page says a refused call costs nothing. That held for the two refusals checked live; it was not checked for every kind.
- A batch's credits are held until a poll sees it finished. They then become the charge Rentometer reports, or the whole hold when it reports none. A cap that is used up by a hold says which batch holds it.
- Every paid call that was sent leaves one line in a ledger next to the journal, so what was bought, and which outcomes were never learned, can still be read after the journal has moved on.

**What reaches the model**

- Responses pass through an allowlist per operation. Signed links, account email, user id and the key's prefix are on no list. A field Rentometer adds later is dropped by default and counted in the result.
- One place has no fixed list of names, because Rentometer documents it as open-ended: what each outside source holds inside an area's facts. There a name must be short and plain, and any name that looks like a link, a credential or an identity is dropped. That check goes by name and can't be complete. The list of sources itself is fixed.
- Error messages name the argument that was wrong and never repeat its value. Rentometer's own error wording is passed on with links, email addresses and your inputs removed.
- Control characters, invisible characters and direction-changing characters in text are shown as escapes.

**Files**

- With no cap set, the server writes nothing to disk.
- The journal folder is created with mode 0700 and its files with 0600. The journal and the ledger hold credit counts, tool names, times, keyed hashes, batch ids and wallet balances: no address, token, result or key. Symlinks are refused. A ledger that can't be written is logged and never changes what a paid call does; the journal decides.
- A report PDF is saved only into the folder you named at launch, under a name the server derives, by a staged write and a no-overwrite link. A caller can't supply a path. On a platform that can't do both safely, the save tool is not registered.

## What is not protected

- **A compromised machine or user account.** Anything that can read the server's environment can read the key, and anything that can rename or delete the journal folder can reset the caps, at once and without a restart.
- **An agent that also has a shell or a file tool.** It runs as you. It can edit the server's settings or remove the state folder, and the caps go with them. For a run nobody watches, give the agent this server alone. The README has the steps.
- **A model that ignores what it is told.** The caps, the single send and the allowlists are code. "Say the cost first", "don't reword a blocked call" and "order a report only when asked" are sentences a model reads, and no run of a model against them has been scored.
- **A key you put in a config file.** The README shows how to start the server through a secret manager.
- **Spend made elsewhere.** The caps count what this server spends on this machine. They don't see the website, other tools or other machines.
- **An unknown outcome.** The server can't tell whether Rentometer charged for a request whose answer was lost. It assumes it did.
- **What your AI client does with a result.** Results go to the client and its model provider, and are kept under their terms. Text inside a result was written by others; escaping it doesn't stop a model from acting on ordinary words. Be careful when the same assistant also has tools that send, post or pay.
- **A hostile PDF.** A saved report is a file from the internet. The server checks that it looks like a PDF and nothing more.
- **Windows.** The paid tools and report saving are not registered there, because the journal's lock and the safe file write are POSIX-only.
- **Dependencies when installed from an index.** The lock file pins and hashes every dependency for a clone installed with `uv sync --frozen`. A launcher that installs the package by name resolves version ranges when it installs.
- **Live behaviour not yet observed.** Every operation was called against the real API, and two refusals were seen to cost nothing. A batch with a failed row, a failed report and the other kinds of refusal were not seen, and follow Rentometer's documentation. See "Known limits" in the README.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting on this repository ("Report a vulnerability" under the Security tab). Don't open a public issue for something that exposes a key or lets a tool spend past a cap.

Never include a real API key, a real address or a real Rentometer response in a report. A made-up value that shows the shape is enough.
