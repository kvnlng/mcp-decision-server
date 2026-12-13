# Serving decisions to agents

`decision-server` offers a scenario's decisions as MCP tools ([scenario.md](scenario.md#tools)). It loads CLM once at
start-up and answers calls until stopped; loading messages go to stderr. The flags, the identity-provider steps, the
exact rules of tool selection and the trace format and measurements are in [serving-reference.md](serving-reference.md).

## On this computer, over stdio

```bash
uv run decision-server my_scenario.toml [--review]
```

The client starts the server and talks over stdin and stdout. For Claude Code:

```bash
claude mcp add decisions -- uv run --directory /path/to/this/repo decision-server my_scenario.toml
```

Loading CLM takes a few seconds; if a client gives up, raise its start-up timeout (Claude Code:
`MCP_TIMEOUT=60000 claude`).

## For agents elsewhere, over HTTP

```bash
export DECISION_SERVER_KEY=<a long random key>
uv run decision-server my_scenario.toml --http [--host 127.0.0.1] [--port 8000] [--review]
```

The address is `http://<host>:<port>/mcp`, MCP's Streamable HTTP, without sessions. **Every request must send
`Authorization: Bearer <key>`**, with `Bearer` in any letter case. Anything else gets
`401 {"error": "missing or wrong key"}`, and the server will not start without the key variable. It listens on this
computer only by default; for callers elsewhere, set `--host`, name their address with `--allowed-host`, and put HTTPS
in front, since the key travels in every request.

A text CLM reads may be at most 32,000 characters, in `decide`, `decide_many`, `check_call` (with its call),
`correct` and an environment's judge tools; a longer one is refused. CLM reads only its last 2,048 tokens, and a
longer text would hold up other callers while it is read.

Leave out `--review` for real callers: any caller with the key could save corrections, which become training data.

For Claude Code: `claude mcp add --transport http decisions http://127.0.0.1:8000/mcp --header "Authorization: Bearer
<the key>"`, then `/mcp` to see the tools. The MCP Inspector connects as an outside agent would
([below](#inspecting-a-server)).

Every flag, with its default: [the flags](serving-reference.md#the-flags).

To change a key without a break, list more keys in a file (`--key-file`), add the new one, reload or restart, move
the agents over, then remove the old one; a reload that cannot read the key file keeps the old keys and says why.
For an environment, `--portal PORT` also serves the [portal](portal.md), the administrator's page, from the same
process.

### With tokens from your identity provider (OAuth)

Instead of a shared key, the server takes OAuth JWTs from any OIDC issuer (Keycloak, Entra ID and others), checked for
signature, issuer, audience, expiry and scopes. Each caller is known by name, and access is granted and removed in the
identity provider; the server never issues tokens.

```bash
uv run decision-server my_scenario.toml --http --auth oauth \
    --issuer https://login.example.org/realms/clm --audience decision-server --scope decide \
    --resource-url https://decisions.example.org/mcp
```

What is accepted and refused, and the Keycloak and Entra ID steps:
[reference](serving-reference.md#with-tokens-from-your-identity-provider-oauth).

### Inspecting a server

The Inspector's page is described in [getting-started.md](getting-started.md#2-look-inside-the-server). A server already
running over HTTP is reached with its address and the `Authorization` header: on the page, or from the command line, for
a check you can repeat (the command line needs Node; `npx` downloads the Inspector):

```bash
export DECISION_SERVER_KEY=<a long random key>
uv run decision-server my_environment/environment.toml --http --port 8000
# in another shell
npx -y @modelcontextprotocol/inspector@2.13.0 --cli http://127.0.0.1:8000/mcp --transport http \
    --header "Authorization: Bearer <the key>" --method resources/list
```

The other methods are `tools/list`, `resources/templates/list` and `prompts/list`. To read or get one, add
`--method resources/read --uri "rule://<a rule>"`, `--uri "document://<collection>/<id>/<passage>"`, or
`--method prompts/get --prompt-name answer_question --prompt-args "question=Where should the Platform team meet?"`. Each
prints JSON: a rule or a passage as JSON, the prompt as one user message
([environment.md](environment.md#resources-a-prompt-and-context)). The scenario server offers tools only.

## Sensitive reads: the client and the host

An environment marks its sensitive reads in the `[sensitive]` table
([reference](environment-reference.md#sensitive-reads)). A read asked for without the elevated scope neither answers with
data nor fails: it answers with an elevation result — a single-use nonce, the scope the read needs, and its
classification. Two optional components let a person confirm each sensitive read at the moment it is asked for.

The **client** runs beside its server, shipped by the implementer: one per server, shared by that server's users. It
is a thin proxy that forwards each call on a fresh connection carrying the caller's token and, on a retry, the
elevation headers, and relays results unchanged; it renames nothing, verifies no token and holds no state, so the
server decides. Its file names the server:

```toml
[client]
name = "handbook"
server = "http://127.0.0.1:8000/mcp"
```

The **host** runs on the user's machine; the agent starts it, as it starts a decision server. It aggregates the
clients behind one interface — each client's tools prefixed with the client's name — signs the user in against the
shared identity provider, and keeps the token in memory only. Its file names the provider and the
clients:

```toml
[identity]
issuer = "https://login.example.org/realms/clm"
client_id = "decision-host"
scopes = ["decide"]

[[client]]
name = "handbook"
url = "https://handbook.example.org/mcp"
```

The three commands, from the server out:

```bash
uv run decision-server my_environment/environment.toml --http --auth oauth \
    --issuer https://login.example.org/realms/clm --audience decision-server --scope decide --audit audit.sqlite3
uv run decision-client client.toml
uv run decision-host host.toml
```

On first use the host signs the user in. When a call answers with the elevation result, the host shows a local page —
which client, which tool, the arguments, the classification, and the line that the read is logged and would be
explained in an audit — and the user acknowledges or declines. Acknowledging signs the user in again with the elevated
scope and retries the call; the agent sees only the outcome. A declined check, a failed sign-in or a refused retry is
one line, with the read not having happened.

The elevated token is kept for its life, so later sensitive reads go through without the check until it expires; a
refresh that keeps the scope extends the window, so the issuer should give elevated tokens a short expiry. Every
read is logged either way, and a read that went through without the check has no nonce in its row.

The server writes each sensitive read and refusal to the `--audit` file before the answer goes back: the user, the
client, the tool, the record, the classification, the scope, the nonce, the token's issue time, the acknowledgment
time, and the outcome. A sensitive environment is never served with a key or over stdio, and will not start without
`--audit`.

## Choosing the tools, and a read-only server

By default a server offers every tool it has. An operator can offer fewer, for a scenario or an environment:

```bash
# only the scenarios (describe is always offered: agents start with it)
uv run decision-server my_environment/environment.toml --tools "describe,scenario_*"
# everything but the queries and one decision
uv run decision-server my_environment/environment.toml --exclude-tools "query_*,decision_budget"
# routing that decides and informs but opens no case
uv run decision-server my_scenario/scenario.toml --read-only
```

- This limits what agents are offered; it is not an access boundary. The key or OAuth is the boundary: a caller you
  would not trust with a tool should have no access to the server at all.
- `--read-only`: a routing scenario's `decide` and `decide_many` run every informing tool and no acting tool; each
  acting tool is reported `skipped` with the reason "read-only server", and both tools are marked read-only. `--review`
  writes the record, so the two together stop start-up. An environment's tools only read already, so `--read-only`
  changes nothing but `describe`. Either way `describe` says `"read_only": true` and each trace line carries
  `read_only`.

How names and patterns match, what a left-out tool takes with it, the file's `[serve]` table and a check with the
Inspector: [reference](serving-reference.md#choosing-the-tools-and-a-read-only-server).

## Databricks

Not tried yet. Databricks agents can call an outside MCP server over Streamable HTTP: an administrator registers it in
Unity Catalog as an MCP service, with its address and key, and Python agents, AI Playground and Genie Code can use it.
Unity Catalog's HTTP connections also offer OAuth machine-to-machine (client ID, secret, token endpoint, scope), which
would fit `--auth oauth` with an Entra app role. Databricks must reach the address: a public HTTPS address or a
private network link, allowed by your workspace's outbound network rules.

## Where the time goes

```bash
uv run decision-server my_scenario.toml --http --trace calls.jsonl
uv run decision-trace-report calls.jsonl [--since 2h] [--until 15m]
```

What a trace line and the report hold: [reference](serving-reference.md#where-the-time-goes). How a batch is packed:
[one at a time or many at once](serving-reference.md#one-at-a-time-or-many-at-once). Decisions a second on a Mac and on
GPUs, one at a time and in batches: [findings](findings.md#serving-speed).

## On Linux

CLM runs inside the server's process, on the backend the scenario's `[clm]` table names. Which backend fits which
machine, and what each needs, is in [models.md](models.md); what has been checked, the A100 included, is in
[findings](findings.md#backends-checked). To install without a checkout, in a virtual environment:

```bash
sudo apt install build-essential python3.12-dev   # PyTorch's Triton compiles a helper on first use
pip install "mcp-decision-server[clm] @ git+https://github.com/kvnlng/mcp-decision-server"
decision-server <scenario> --http --host 0.0.0.0       # with DECISION_SERVER_KEY set
```

In a checkout, `uv sync` and `CLM_TEST_BACKEND=torch uv run pytest -m slow -k real_server -s` run CLM on the GPU
through the server.
