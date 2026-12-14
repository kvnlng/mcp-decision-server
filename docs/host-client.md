# The host and the client

The runbook for running the chain: what the client and the host are and where each runs, the two config files with
every key, the commands in order, what the user sees at run time, the audit, and the errors. The overview is in
[serving.md](serving.md#sensitive-reads-the-client-and-the-host), and a runnable example — a made-up investigation
collection read only after the person checks the read — is in
[examples/sensitive_reads](../examples/sensitive_reads/README.md).

## What they are, and where each runs

The **client** is a thin proxy beside one decision server, shipped by the implementer: one per server, shared by
that server's users. It forwards each call on a fresh connection carrying the caller's token and, on a retry, the
elevation headers; it renames nothing, verifies no token and holds no state — the server decides.

The **host** is an MCP server over stdio on the user's machine; the agent starts it, as it starts a decision server.
It aggregates the clients behind one interface — each client's tools prefixed with the client's name — signs the
user in against the shared identity provider, and keeps the token in memory only.

A sensitive read asked for without the elevated scope neither answers with data nor fails: it answers with an
elevation result — a single-use nonce, the scope the read needs, its classification. From there the host, the check
and the retry do the rest. The chain fails closed: no host, no fresh token, no read. A sensitive environment is
never served with a key or over stdio, and will not start without `--audit`.

## A quickstart on one machine

The example stands the whole chain up on one machine, with a fake issuer and a made-up collection
([examples/sensitive_reads](../examples/sensitive_reads/README.md)). From the repository root:

```bash
set -a; . ./.postgres-local.env; set +a        # or set DECISION_DOCUMENTS_PASSWORD yourself
uv run decision-load-documents examples/sensitive_reads/environment.toml investigations \
    examples/sensitive_reads/investigations.jsonl --source "Meridian investigation files (made up)"
uv run python examples/sensitive_reads/fake_issuer.py
uv run decision-server examples/sensitive_reads/environment.toml --http --port 8000 \
    --auth oauth --issuer http://127.0.0.1:8085/realms/clm --audience decision-server \
    --scope decide --audit examples/sensitive_reads/audit.sqlite3
uv run decision-client examples/sensitive_reads/client.toml
uv run decision-host examples/sensitive_reads/host.toml
```

The fake issuer asks no questions and signs a token for anyone who completes the exchange; it is a stand-in so the
chain runs on one machine, never for real use. The last command is what the agent runs. On a sensitive read the user
sees two browser windows — the check, then the elevated sign-in — and a declined check or a failed sign-in is one
line, with the read not having happened.

## The two files

The client's file names its server:

```toml
[client]
name = "meridian"
server = "http://127.0.0.1:8000/mcp"
```

`name` is text — the name the host gives the client's tools, each becoming `<name>__<tool>` — and `server` is an
http or https address. The client's flags are `--host` (default `127.0.0.1`) and `--port` (default `8100`); its
address is `http://<host>:<port>/mcp`.

The host's file names the provider and the clients:

```toml
[identity]
issuer = "http://127.0.0.1:8085/realms/clm"
client_id = "decision-host"
scopes = ["decide"]

[[client]]
name = "meridian"
url = "http://127.0.0.1:8100/mcp"
```

- `identity.issuer` is required: the issuer's URL, https — or http on this computer (`localhost`, `127.0.0.1`,
  `::1`). Plain http to another computer refuses with one line.
- `identity.client_id` (default `decision-host`) is the public client's id at the issuer.
- `identity.scopes` is a list of text, default none: the base scopes every sign-in asks for. The elevated scope
  comes from each read's elevation result, never from this list.
- Each `[[client]]` has a `name` (text) and a `url` (an http or https address); there is at least one, and each
  name once — a name twice stops start-up, because each client's tools carry the client's name.

The host's sign-in callback is fixed at `http://127.0.0.1:8401/callback` — not a setting in the file.
`decision-host` takes the file and nothing else.

## With your own identity provider

The server side — what a token must carry and what is refused — is in
[serving-reference.md](serving-reference.md#with-tokens-from-your-identity-provider-oauth) (Keycloak checked with
26.8.1, Entra not tried). The host's public client in Keycloak is **not tried yet**, written from the standard
flow:

1. The same realm `clm`, a client scope `decide` and one per `[sensitive]` scope, each with "Include in token
   scope" on.
2. A public client `decision-host` — Client authentication off, Standard flow on, Implicit flow and Direct access
   grants off.
3. A redirect URI `http://127.0.0.1:8401/callback`, exact.
4. An audience mapper on that client, adding `decision-server` to the access token's audience.
5. The scopes as optional client scopes on that client (or Full scope allowed).
6. `host.toml`'s `issuer` the realm's URL and `scopes` the base scopes only — the elevated scope comes from each
   read's elevation result.

The host signs in with PKCE S256, and with `prompt=login` when elevated, so the issuer may require a fresh
credential.

## What happens at run time

**Sign-in** happens on the host's first call: it discovers the issuer's endpoints, opens the browser at the
authorize endpoint (PKCE S256, with a `state` the callback must carry), listens on the callback, and exchanges the
code for a token. The token lives in the host's memory only, and is never written to disk.

**Renewal** comes 30 seconds before a token ends, if the issuer gave a refresh token. A refresh that keeps the
scope extends the window, so give elevated tokens a short expiry.

**The check** comes when a call answers with the elevation result: the host serves the notice on a free port and
opens the browser — which client, which tool, the arguments, the classification, and the line that the read is
logged — with the two answers, each POST carrying the page's own token, so a POST from elsewhere answers nothing.
Acknowledging signs the user in again — `prompt=login`, the elevated scope added to the base — and retries the call
once, carrying `Elevation-Nonce` and `Elevation-Acknowledged`. The server checks the nonce against the tool, the
exact arguments and the user, that the token was asked for after the read, and that the token carries the scope.

The elevated token is kept for its life: later sensitive reads go through without the check until it expires. The
nonce is single-use — any presentation consumes it — and lives 300 seconds; a read must be answered within that
window.

## The audit

The `--audit` file is SQLite. Its `reads` table holds twelve columns — `user`, `client_id`, `tool`, `arg_hash`,
`record`, `version`, `classification`, `scope`, `nonce`, `token_iat`, `acknowledged_at`, `outcome` — one row per
read or refusal, committed before the answer goes back. The framework writes no `version`. A call that answered
with the elevation result is not a row; the rows are the reads and the refusals. Every read is logged either way:
a read that went through without the check has no nonce in its row.

A document read's `record` is `<collection>/<id>` (`investigations/inv-001`); otherwise the record the owner's code
named (`elevation.name_record`), else the arguments' hash. `acknowledged_at` is the host's word — context, not
proof; the proof is the fresh token, which the server checks against the issuer's keys as it checks any token.

Reading it:

```bash
sqlite3 examples/sensitive_reads/audit.sqlite3 \
    "SELECT user, tool, record, scope, outcome, nonce IS NOT NULL AS has_nonce FROM reads"
```

## Troubleshooting

Each is one line, and the read did not happen.

| The line | What it means | What to do |
|---|---|---|
| `the sensitive reads (…) take tokens from an identity provider: start with --http --auth oauth; they are not served with a key or over stdio` | The environment has `[sensitive]` reads and the server was started without HTTP and OAuth | Start the server with `--http --auth oauth` |
| `the sensitive reads (…) are logged: give --audit FILE` | A sensitive environment was started without `--audit` | Give `--audit FILE`; a sensitive environment will not start without it |
| `client.name: <name> is named twice; each client's tools carry the client's name` | Two `[[client]]` entries share a name | Give each `[[client]]` its own name |
| `the sign-in cannot listen on http://127.0.0.1:8401/callback: …` | The callback port is taken | Free the port; the port is fixed, not a setting |
| `the issuer must be https (or http on this computer: localhost, 127.0.0.1, ::1), not …` | The issuer is plain http on another computer | Use an https issuer, or run it on this computer |
| `the sign-in was not completed in time` | The browser never came back within 300 seconds | Start the sign-in again and answer the browser within five minutes |
| `<tool>: the elevation check did not pass; ask again` | The nonce was spent, expired, or names another tool, arguments or user | Ask again for a fresh one |
| `the client <name> did not answer: …` | The client or its server is down | Start it; the host tries again on the next listing |
| `<client>:<tool>: the check was not answered in time; the read did not happen` | The page waited out the nonce's 300 seconds | Answer the check sooner |
| `<client>:<tool>: the user declined the read; it did not happen` | The person declined | Nothing was read; ask again to be asked once more |

## Where to read more

- The overview: [serving.md](serving.md#sensitive-reads-the-client-and-the-host).
- The `[sensitive]` table: [environment-reference.md](environment-reference.md#sensitive-reads).
- The elevation headers: [serving-reference.md](serving-reference.md#the-elevation-headers).
- The example: [examples/sensitive_reads](../examples/sensitive_reads/README.md).
- The mechanism, run end to end in the suite: `tests/test_elevation_end_to_end.py`.