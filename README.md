# tgsearch-mcp

Read-only Telegram search for MCP hosts (Claude, VS Code, Cursor, …), built on
your own user account over MTProto — **find a chat, then find the message, fast**.

Most Telegram MCP servers are download wrappers: to "search" they export history
and filter it locally. This server uses Telegram's **server-side search**
(`messages.search`, `messages.searchGlobal`), so a query over a 100k-message
channel returns in well under a second instead of minutes.

## Why not `tdl`/`tdl-mcp`

| | `tdl-mcp` | `tgsearch-mcp` |
| --- | --- | --- |
| Search messages | export history + local filter | `messages.search` (server-side) |
| Text messages | media-only unless `--all` | everything |
| Public chat directory | no | `contacts.search` |
| Connection | new `tdl` process per call | one persistent MTProto client |
| Local index | no | optional SQLite FTS5 cache |

`tdl` remains a good companion for media downloads; this server is for search.

## Install

```sh
pipx install tgsearch-mcp     # or: uv tool install tgsearch-mcp
```

Requires Python ≥ 3.10 and a Python build with SQLite FTS5 (default on CPython
from python.org, Homebrew and distro packages).

## Quick start (browser)

```sh
tgsearch-mcp setup
```

Opens <http://127.0.0.1:8765> in your browser. The page walks through the app
credentials, shows the QR code as an image, asks for the two-step password when
the account has one, and ends with a ready-made config for OpenCode, Claude Code,
Claude Desktop or Cursor.

If a session is already stored, the page first asks Telegram whether it still
works. A revoked session is removed from `config.json` and replaced with a fresh
QR login instead of being reported as connected; when Telegram is unreachable the
session is kept and the page only warns that it could not be checked.

The page listens on loopback only, is protected by a one-time key printed in
the terminal, and stores a new session only when the login finishes (the one
exception is removing a session Telegram has already revoked). It speaks Russian
and English (the `RU`/`EN` switch is in the corner; the first visit follows the
browser language). Use `--port` when 8765 is busy and `--no-browser` over SSH
(then forward the port: `ssh -L 8765:127.0.0.1:8765 <host>`). The terminal flow
below does the same thing without a browser.

## 1. Create a Telegram app (one time)

Go to <https://my.telegram.org> → *API development tools* → create an app.
Note the `api_id` and `api_hash`.

### Check them without logging in

From a source checkout (pipx users can skip this and pass `--api-id`/`--api-hash`
to `login`, or set `TG_API_ID`/`TG_API_HASH`):

```sh
cp .env.example .env        # then fill TG_API_ID / TG_API_HASH
python scripts/check_api.py
```

`scripts/check_api.py` looks for the pair in CLI flags → environment → `.env`
→ `config.json`, connects to Telegram and proves the pair is accepted by
requesting a pre-login QR token (it expires unused: no code, message or
notification is sent). `--save` stores a validated pair in `config.json` so
`tgsearch-mcp login` and `serve` pick it up, `--json` is for scripts. Exit
codes: `0` ok, `1` rejected or network error, `2` not configured.

Fill in `.env` like this:

```sh
TG_API_ID=12345678
TG_API_HASH=0123456789abcdef0123456789abcdef
```

## 2. Log in (one time)

```sh
tgsearch-mcp login            # QR: Settings → Devices → Link Desktop Device
tgsearch-mcp login --phone +79991234567   # phone + code (+ 2FA password)
```

You can also pass `--api-id`/`--api-hash`, set `TG_API_ID`/`TG_API_HASH`, or
run `python scripts/check_api.py --save` first to persist validated ones.
The session string is stored in `$XDG_CONFIG_HOME/tgsearch-mcp/config.json`
(`~/.config/tgsearch-mcp/config.json`) with mode `0600`.
The account shows up in Telegram → *Settings → Devices*; revoke it there or with
`tgsearch-mcp logout`.

## 3. Register the server

**OpenCode (V2 config, `opencode.json`):**

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "telegram": {
        "type": "local",
        "command": ["tgsearch-mcp", "serve"]
      }
    }
  }
}
```

The same from the CLI: `opencode mcp add telegram -- tgsearch-mcp serve`
(add `--global` to make it available in every project).

**Codex (`~/.codex/config.toml`, or `.codex/config.toml` in a project):**

```toml
[mcp_servers.telegram]
command = "tgsearch-mcp"
args = ["serve"]
```

Or from the CLI: `codex mcp add telegram -- tgsearch-mcp serve`.

**Claude Code / Claude Desktop / VS Code / any `mcpServers` host:**

```json
{
  "mcpServers": {
    "telegram": {
      "command": "tgsearch-mcp",
      "args": ["serve"]
    }
  }
}
```

`serve` is the default, so `"args": []` works too. Use `python -m tgsearch_mcp`
if you installed the package into a specific interpreter.

## HTTP mode (optional)

`serve` can also expose MCP over HTTP so one host instance can serve sandbox
VMs without sharing `config.json`, `api_id`/`api_hash`, the session string or
the local index:

```sh
tgsearch-mcp serve --transport streamable-http --host 127.0.0.1 --port 8788 --json-response
```

The default `stdio` mode and port choice are unchanged. Available flags:
`--transport {stdio,streamable-http}`, `--host`, `--port`, `--path`,
`--stateless-http`, `--json-response`/`--no-json-response`, and repeatable
`--allowed-host`. A non-loopback listener requires a bearer token.

HTTP mode provides:

- `POST/GET <path>` — Streamable HTTP MCP (default `/mcp`);
- `GET /healthz` — `{"status":"ok","version":"...","logged_in":...}` without
  a token, never exposing paths or secrets;
- bearer auth via `TGSEARCH_HTTP_TOKEN` or `TGSEARCH_HTTP_TOKEN_FILE` (mode
  `0600`, ≥32 characters), checked in constant time with `401` +
  `WWW-Authenticate: Bearer` on failure; `/healthz` is exempt;
- DNS-rebinding allowlist, JSON audit logs on stderr, token-bucket rate limit
  and a semaphore for heavy indexing calls (all tunable via the env table).

Example client config:

```json
{
  "mcpServers": {
    "telegram": {
      "url": "http://127.0.0.1:8788/mcp",
      "headers": { "Authorization": "Bearer ${TGSEARCH_TOKEN}" }
    }
  }
}
```

Use a token for any non-loopback listener, and keep the port behind your
firewall; the server refuses to bind a non-loopback address without auth.

## Verify it works

No Telegram account needed:

```sh
pytest -q                     # unit tests: parsing, FTS5 index, tool catalog, docs sync
python scripts/smoke.py       # offline: boots the server over stdio without credentials
tgsearch-mcp status           # JSON: configured / logged_in / index
python scripts/verify.py      # live: boots the server like a real host
```

`scripts/smoke.py` is what CI runs: empty temp directory, no `TG_*` variables,
no network — it checks the 13-tool catalog and that `tg_status` degrades softly.
`scripts/verify.py` prints the same catalog and calls `tg_status`; when the
session is authorized it also runs find → search → context. Exit codes:
`0` ok, `1` protocol failure, `2` not logged in yet.

With a real account:

```sh
tgsearch-mcp login                                          # QR or --phone
python scripts/verify.py --find quant --query "sharpe ratio"
python scripts/verify.py --chat @durov --query test          # any public chat
```

To watch the raw JSON-RPC exchange, run `tgsearch-mcp serve` and pipe
newline-delimited `initialize` / `tools/list` / `tools/call` messages into it —
that is exactly what the script does.

## Tools

| Tool | What it does |
| --- | --- |
| `tg_status` | Config, login, account and index health. Never errors. Start here. |
| `tg_find_chats` | Search your dialogs and the public directory; carries `last_message_date` and supports `sort="activity"`. |
| `tg_get_chat` | About, members, pinned message, forum flag, link, restrictions. |
| `tg_get_chat_members` | Group/supergroup members with `user_id`, name, username and role. |
| `tg_list_contacts` | The account's own contact list (name filter, phones opt-in). |
| `tg_list_topics` | Forum topics of a supergroup (with `topic_id`). |
| `tg_search_messages` | **Server-side search inside one chat**: query, kind, dates, sender, topic. |
| `tg_search_global` | Search across every chat the account can see. |
| `tg_get_messages` | History by `ids` / `before_id` / `after_id` / `around_id`. |
| `tg_index_chat` | Build/refresh the optional local FTS5 index for one chat; resumable `new` / `older` backfill. |
| `tg_index_dialogs` | Index dialogs in bulk within budgets, continuing each chat's saved cursors. |
| `tg_index_status` | Per-chat index coverage, partial/stale state, offline. |
| `tg_search_index` | Local search across indexed chats with date/sender/media filters; OR fallback. |

`chat` accepts `@username`, `https://t.me/...` links, and numeric ids
(`-100…` works); the same refs work in `chats=[…]` for `tg_search_index`.

Typical agent flow:

```
tg_find_chats("quant trading")        → ref: @quant_channel
tg_search_messages("@quant_channel", "backtest Sharpe")
tg_get_messages("@quant_channel", around_id=1234, limit=20)   → context
```

The server's instructions teach the agent a few loops that keyword search
cannot do on its own:

| Question | Calls |
| --- | --- |
| Who asked X and got no reply? | `tg_search_messages` → `tg_get_messages(around_id=…)` → check `reply_to` |
| Which chats went quiet? | `tg_find_chats(scope="dialogs", sort="activity")` → filter `last_message_date` |
| Who is in both groups? | `tg_get_chat_members` per chat → intersect `user_id` |
| What happened across support chats? | `tg_search_index(chats=[…], min_date=…)` → group and dedupe by `link` |

Everything is read-only: there is no code path that sends, edits, deletes,
joins or leaves a chat.

## Local index (optional)

Server-side search is exact but capped by Telegram's own tokenizer. For large
histories you query repeatedly, or for offline search:

```
tg_index_chat("@big_channel", limit=20000)   # new messages + resumable backfill
tg_index_dialogs(total_limit=10000)          # backfill/refresh dialogs in bulk
tg_index_status(only_incomplete=True)        # what still needs older history
tg_search_index("шарп коэффициент")          # prefix match, Russian-friendly
tg_search_index("шарп цена", chats=["@big_channel", "@deals"], min_date="2026-01-01")
```

Indexing keeps two independent cursors per chat: new messages since the
indexed maximum and a resumable backfill down through older history. Large
histories are covered across repeated calls; `tg_index_chat(direction="new")`
refreshes only new messages, `direction="older"` continues the backfill, and
`auto` does both within the budget. On `FloodWait` the response carries
`stopped.retry_after` and the saved cursors, so the next call continues from
the same place without gaps. `state.backfill_done=false` means older history
may still be missing; `tg_search_index` sets `partial_index: true` and lists
`partial_chats` when the searched chats are not fully backfilled yet.

`tg_search_index` searches **all indexed chats** unless you pass `chat` or
`chats`, and filters by date range, sender, media and topic. With
`sort="relevance"` results are BM25-ranked, with `sort="date"` newest first.
When an AND query matches nothing, it retries with OR and sets
`relaxed: true` — the caller must treat those hits as partial.

The index also stores `reply_to`, so "questions without answers" can be
computed offline: find candidate messages, then check whether any indexed
message replies to them.

The index lives in `$XDG_DATA_HOME/tgsearch-mcp/index.sqlite3`
(`~/.local/share/tgsearch-mcp/index.sqlite3`) and stores message text.
Delete it (or set `TGSEARCH_INDEX`) to keep text out of the default location.
Server-side search remains the primary path — the index is a cache, not a
mirror, and only covers chats you explicitly indexed.

## Files

Follows the XDG Base Directory spec (`XDG_*` values must be absolute; relative
values are ignored):

| Path | Contents |
| --- | --- |
| `$XDG_CONFIG_HOME/tgsearch-mcp/config.json` | `api_id`/`api_hash`, session string (`0600`) |
| `$XDG_DATA_HOME/tgsearch-mcp/index.sqlite3` | optional local FTS5 index (`0600`) |

`TGSEARCH_HOME` replaces both directories with a single one (handy for tests or
a portable setup), and `TGSEARCH_INDEX` overrides just the index file.

### Several accounts

There is one session per process, by design: a second account is a second
isolated home. Give each its own home and register two MCP servers in your
client:

```sh
TGSEARCH_HOME=~/.tg-work tgsearch-mcp login
TGSEARCH_HOME=~/.tg-personal tgsearch-mcp login
```

```json
{
  "mcpServers": {
    "telegram-work": { "command": "tgsearch-mcp", "args": ["serve"], "env": { "TGSEARCH_HOME": "/home/me/.tg-work" } },
    "telegram-personal": { "command": "tgsearch-mcp", "args": ["serve"], "env": { "TGSEARCH_HOME": "/home/me/.tg-personal" } }
  }
}
```

Each server has its own config, session and index; nothing is merged into one
response unless the assistant decides to. Accounts are never mixed
server-side.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `TG_API_ID` / `TG_API_HASH` | — | Telegram app credentials |
| `TG_SESSION_STRING` | — | Session string (overrides `config.json`) |
| `XDG_CONFIG_HOME` | `~/.config` | Config base (`…/tgsearch-mcp/config.json`) |
| `XDG_DATA_HOME` | `~/.local/share` | Data base (`…/tgsearch-mcp/index.sqlite3`) |
| `TGSEARCH_HOME` | — | Fixed dir for both config and index |
| `TGSEARCH_INDEX` | `$XDG_DATA_HOME/tgsearch-mcp/index.sqlite3` | Local index path |
| `TGSEARCH_TIMEOUT` | `60` | Per-request timeout, seconds |
| `TGSEARCH_DIALOG_LIMIT` | `1000` | Max dialogs fetched per listing |
| `TGSEARCH_INCLUDE_ARCHIVED` | `true` | Include archived dialogs |
| `TGSEARCH_DIALOG_TTL` | `300` | Dialog cache TTL, seconds |
| `TGSEARCH_INDEX_TEXT_LIMIT` | `10000` | Max chars stored per message |
| `TGSEARCH_HTTP_TOKEN` | — | HTTP bearer token (≥32 chars; required for non-loopback) |
| `TGSEARCH_HTTP_TOKEN_FILE` | — | File with bearer token (`0600`), read at startup |
| `TGSEARCH_HTTP_ALLOWED_HOSTS` | `host:port` from CLI | DNS-rebinding Host allowlist (comma/space separated) |
| `TGSEARCH_HTTP_MAX_SESSIONS` | `32` | Max concurrent stateful MCP sessions |
| `TGSEARCH_HTTP_SESSION_IDLE_TIMEOUT` | `1800` | Idle session timeout, seconds |
| `TGSEARCH_HTTP_MAX_BODY_BYTES` | `4194304` | Max HTTP request body (4 MiB) |
| `TGSEARCH_HTTP_RATE_PER_MIN` | `60` | Tool calls per minute per client token/IP |
| `TGSEARCH_HTTP_MAX_CONCURRENT` | `4` | Concurrent heavy indexing calls (`tg_index_*`) |

## Limitations

- **Private chats** are searchable only if the account is a member (or has
  access via a folder/link). Private invite links are not auto-joined.
- **Secret chats (E2E)** are not accessible through MTProto sessions.
- `contacts.search` matches chat **titles/usernames**, not message content.
  `searchGlobal` covers chats the account can reach — not arbitrary public
  channels you never opened. Indexing a public channel requires reading it.
- Telegram applies rate limits; the server surfaces `FloodWait` as
  `retry_after` instead of hanging, and caps concurrency.
- Automated crawling of many channels is against the spirit of Telegram's
  terms and can get an account limited. Keep ranges modest and prefer
  server-side search over mass indexing.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/python scripts/smoke.py
.venv/bin/tgsearch-mcp status
.venv/bin/python -m build
```

Tests cover query building, formatting/parsing, the FTS5 index, the MCP tool
catalog and README/AGENTS.md sync; they never touch the network.

Agent rules live in [`AGENTS.md`](AGENTS.md), which OpenCode and VS Code
Copilot read natively; there are no vendor-specific rule files.
Releases are tagged `vX.Y.Z` on `main`; `.github/workflows/release.yml` verifies
the tag and publishes to PyPI via trusted publishing.

## Security

This server runs **locally** (stdio by default, optional HTTP on loopback or a
private gateway): your Telegram data goes from Telegram to your machine and
then to the model provider you already use. There is no hosted copy, no
account to register and no OAuth token — unlike hosted Telegram MCP services,
which necessarily see the messages server-side. In HTTP mode require a bearer
token; never expose an unauthenticated listener on an external interface.

The session string is a **full credential for your Telegram account** — anyone
who has it can act as you. It is stored with mode `0600` under
`$XDG_CONFIG_HOME/tgsearch-mcp`, never logged, and never sent anywhere except
Telegram itself. Protect it like an SSH key.

`tgsearch-mcp setup` binds to `127.0.0.1` only and requires the one-time key it
prints in the terminal, so another page open in the same browser cannot drive
the login. The page never returns the session string: it only reports the
account, and the terminal keeps showing `config.json` untouched until the login
completes. The two-step password is used once and not stored.

## License

MIT.
