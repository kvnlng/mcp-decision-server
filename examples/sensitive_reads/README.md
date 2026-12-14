# Sensitive reads

**Not advice about anything.** Meridian Logistics and its investigation files are made up, as in the other examples.

This is the framework's example of the **host**, the **client** and the check on a sensitive read: Meridian's (made
up) internal investigation files in PostgreSQL with pgvector, read only after the person acknowledges the read and
signs in again, with every read logged. The runbook — every key of the two config files, the commands, what happens
at run time, the audit and the errors — is in [docs/host-client.md](../../docs/host-client.md).

## What runs where

Four processes, on one machine. The issuer, the server and the client each run in their own terminal; the host is
what the agent starts:

| Process | Port | What it is |
|---|---|---|
| `fake_issuer.py` | 8085 | A stand-in OIDC issuer: discovery, keys, an authorize that redirects straight back, and a token endpoint that signs a token the real server accepts |
| `decision-server` | 8000 | The decision server: the environment, over HTTP, taking tokens from the issuer, logging every sensitive read |
| `decision-client` | 8100 | The client: a thin proxy beside the server, forwarding calls carrying the caller's token |
| `decision-host` | — (stdio) | The host: what the agent starts; it aggregates the client, signs the user in, and shows the check page on a sensitive read. Its sign-in callback is fixed at `http://127.0.0.1:8401/callback` |

The fake issuer asks no questions and signs a token for anyone who completes the PKCE exchange — it is a stand-in so
the chain runs on one machine, **never for real use**; a real issuer's steps are in
[docs/host-client.md](../../docs/host-client.md#with-your-own-identity-provider).

## Prerequisites

- PostgreSQL with pgvector, and `DECISION_DOCUMENTS_PASSWORD` set — the repo's `.postgres-local.env`, as the other
  examples use, or your own. Never a password in a tracked file.
- Ollama with `embeddinggemma` — only to load the collection once.
- Node, for the MCP Inspector.
- The four ports above free.

## Running it

From the repository root, in this order. The issuer, server and client each run in their own terminal and stay up;
the host is what the agent runs.

```bash
set -a; . ./.postgres-local.env; set +a        # or set DECISION_DOCUMENTS_PASSWORD yourself
```

```bash
uv run decision-load-documents examples/sensitive_reads/environment.toml investigations \
    examples/sensitive_reads/investigations.jsonl --source "Meridian investigation files (made up)"
```

```bash
uv run python examples/sensitive_reads/fake_issuer.py
```

```bash
uv run decision-server examples/sensitive_reads/environment.toml --http --port 8000 \
    --auth oauth --issuer http://127.0.0.1:8085/realms/clm --audience decision-server \
    --scope decide --audit examples/sensitive_reads/audit.sqlite3
```

```bash
uv run decision-client examples/sensitive_reads/client.toml
```

```bash
uv run decision-host examples/sensitive_reads/host.toml
```

For Claude Code, the host is what the agent starts:

```bash
claude mcp add meridian -- uv run --directory /path/to/this/repo decision-host examples/sensitive_reads/host.toml
```

## What the user sees

On first use a browser window opens for the sign-in (with the fake issuer it comes straight back — that is the
flow, not a failure). On a sensitive read the check page opens: which client, which tool, the arguments, the
classification, and the line that the read is logged — with **Read it** and **Decline**. Acknowledging opens a
second sign-in (`prompt=login`) and the read goes through; declining is one line and the read did not happen. A
sensitive read must be answered within five minutes: the nonce lives 300 seconds.

## Reading the audit

The `--audit` file is SQLite; its `reads` table holds twelve columns — `user`, `client_id`, `tool`, `arg_hash`,
`record`, `version`, `classification`, `scope`, `nonce`, `token_iat`, `acknowledged_at`, `outcome` — one row per read
or refusal, committed before the answer goes back:

```bash
sqlite3 examples/sensitive_reads/audit.sqlite3 \
    "SELECT user, tool, record, scope, outcome, nonce IS NOT NULL AS has_nonce FROM reads"
```

A document read's `record` is `<collection>/<id>` (`investigations/inv-001`); a read that went through without the
check has no nonce in its row.

## What is checked

The whole chain runs in the test suite (`tests/test_elevation_end_to_end.py`, with a fake store); the runbook page
is [docs/host-client.md](../../docs/host-client.md).
