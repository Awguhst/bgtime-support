# BGTime.tv support bot

A customer support bot for BGTime.tv (Bulgarian TV abroad) as a FastAPI service around the Claude API.
Your platform authenticates the customer and keeps the conversation; it calls one endpoint with the
conversation and gets back the bot's reply, in Bulgarian, plus a flag when a human should take over.

What the bot can do:

- answer from the support knowledge in `context/bgtime.md` (plans, devices, policies, how to cancel,
  what to do when a channel does not play) in the tone of the real support team;
- read the customer's account (plan, status, renewal, payment method, devices) when the question needs it;
- search the real bgtime.tv site for a programme and say on which channel it is, with the geo rules
  of the site applied for where the customer watches from;
- read screenshots the customer attaches (error dialogs, speed tests, payment pages) and answer from them;
- hand off to a human (`escalate: true`) for refunds, payment disputes, unsolved problems or on request.

## Layout

```
app/
  main.py          FastAPI app factory: middleware, error handling, routers, startup/shutdown
  config.py        settings from environment variables (validated at startup)
  auth.py          API-key authentication for /v1 (optional: off while API_KEYS is empty)
  customers.py     customer directories: your platform, as the customer (production), and generated test customers
  schemas.py       request/response models (the OpenAPI docs come from these)
  chat.py          the chat: Claude call, tool loop, language guard
  prompt.py        system prompt = context documents + live channel list
  context.py       reads context/*.md, re-reads on change
  language.py      Bulgarian-only guard for replies
  screenshots.py   the screenshot analyst (vision call) and its report
  conversations.py the debug console's history of real conversations (DEBUG_UI=true only)
  tools/           tools the bot can call: account.py (customer account), shows.py (bgtime.tv search)
  routers/         chat.py (POST /v1/chat, /v1/chat/stream), health.py (/healthz, /readyz), debug.py (/debug/*: test customers, console)
context/           bgtime.md (knowledge and behaviour), status.md (current service notice)
static/debug/      the debug console: index.html, console.css, console.js (served only with DEBUG_UI=true)
data/              conversations.json, the console's history (created at runtime, ignored by git and Docker)
scripts/           Intercom export and mining, validation against real conversations
tests/             pytest suite with a scripted Claude and a canned bgtime.tv
Dockerfile         production image (listens on $PORT, 8000 by default)
railway.json       Railway deployment: Dockerfile build, /readyz health check
```

## Quick start

Python 3.11 or newer.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows;  source .venv/bin/activate on macOS/Linux
pip install -r requirements-dev.txt
copy .env.example .env            # then set ANTHROPIC_API_KEY, DEBUG_UI=true and MOCK_CUSTOMERS=true
uvicorn app.main:create_app --factory --port 8000
```

- Debug console: http://localhost:8000/debug/, with 24 generated test customers to talk as
- API docs: http://localhost:8000/docs (Swagger UI) and http://localhost:8000/redoc
- Tests: `python -m pytest`

The service refuses to start without `ANTHROPIC_API_KEY` and without the two context documents. No
API key is needed by callers until you set `API_KEYS` (do that before anyone else can reach the port).

## Integration

### Authentication

Optional, off by default: while `API_KEYS` is empty the API is open and the startup log says so (fine
on your machine or a private network). In production set `API_KEYS`; then every `/v1` request carries
one of the keys, as `X-API-Key: <key>` or `Authorization: Bearer <key>`. Keys are compared in constant
time; the log shows only a fingerprint. Give each calling system its own key so one can be rotated
without the others. `GET /readyz` reports `auth: "api key"` or `"none"`.

### POST /v1/chat

Stateless: send the whole conversation every time, oldest message first, ending with the customer's
new message. Only the last `MAX_HISTORY` (20) messages reach the model.

```bash
curl -s http://localhost:8000/v1/chat \
  -H "Content-Type: application/json" -H "X-API-Key: $KEY" \
  -d '{
    "customer_id": "c_1001",
    "conversation_id": "conv_8f2a",
    "customer_ip": "217.160.0.1",
    "customer": {"name": "Иван Петров", "country": "DE", "plan": "Standard", "billing_period": "monthly",
                 "status": "active", "renews_at": "2026-11-15", "billed_via": "web",
                 "payment_method": {"type": "visa", "last4": "4242"}, "auto_renew": true,
                 "active_devices": ["Samsung Smart TV"],
                 "last_payment": {"date": "2026-10-15", "amount_eur": 10.99, "result": "success"}},
    "messages": [{"role": "user", "content": "Кога се подновява абонаментът ми?"}]
  }'
```

| Field | Meaning |
|---|---|
| `customer_id` | Your ID of the authenticated customer. The bot can only ever see this customer. |
| `messages` | `[{"role": "user"\|"assistant", "content": "...", "images": [...]}]`, the last one from the user. |
| `session` | The customer's session on your platform (session cookie value or access token); the bot fetches the account with it. Not needed when the browser's cookie arrives with the request. Optional. |
| `customer` | The account, if your backend has it at hand; then nothing is fetched (see "Customer account"). Optional. |
| `customer_ip` | Public IP of the customer's session. The show search uses it to see what the customer sees. Optional. |
| `conversation_id` | Your conversation ID: echoed back, written to the log, and (with `DEBUG_UI=true`) the key of the console's history. Optional. |

Response:

```json
{"reply": "Абонаментът ви се подновява на 15 ноември 2026.",
 "escalate": false,
 "screenshots": [],
 "request_id": "4f1c0b2e9a7d4b3c",
 "conversation_id": "conv_8f2a",
 "usage": {"input_tokens": 6120, "output_tokens": 48, "cache_read_tokens": 5900,
           "screenshot_tokens": 0, "tool_calls": ["get_customer_account"], "duration_ms": 2300}}
```

- `escalate` is true when a human should take over now. Route the conversation to your support inbox
  and stop sending it to the bot.
- `request_id` is also in the `X-Request-ID` response header and in every log line of that request.
  Send your own `X-Request-ID` and it is used instead.
- `conversation_id` is the one you sent (or null), so a response can be matched to its conversation.
- `usage` is for your own metering and dashboards.

Errors are JSON with `detail` and `request_id`:

| Status | When | What to do |
|---|---|---|
| 401 | missing or wrong API key (only when `API_KEYS` is set) | fix the key |
| 413 | body above `MAX_BODY_BYTES`, or an image above 5 MB | shrink the image |
| 422 | invalid request: `detail` says what (last message not from the user, empty message, bad image, bad IP, too many images) | fix the request |
| 503 | Claude could not be reached or refused; the body also has `fallback_reply` (a polite Bulgarian message) and `escalate: true` | show `fallback_reply`, hand off, retry later (`Retry-After` header) |

### POST /v1/chat/stream

The same request and answer, streamed as server-sent events so the reply can be shown while it is being
written (the debug console uses it). Each `data:` line is one JSON object with a `type`:

- `round`: the model starts, or starts again after tools ran; discard any text shown so far.
- `delta`: the next piece of the reply, in order.
- `tool`: the bot is calling a tool (`name`).
- `done`: the complete `/v1/chat` response. Show its `reply`; it can differ slightly from the joined
  deltas (the language guard, or a fallback).
- `error`: what `/v1/chat` would have answered with: `status` and `detail`; for 503 also `fallback_reply`,
  `escalate` and `screenshots`.

Authentication, size and validation errors that happen before the stream starts are plain JSON responses
with the usual status codes. A `: ping` comment line is sent every 15 seconds while nothing else is.

### Screenshots

A user message can carry images: `"images": [{"name": "tv.png", "media_type": "image/png", "data": "<base64>"}]`
(PNG, JPEG, GIF or WebP, up to 4 per message, 5 MB each; a data URL is accepted). `content` may be
empty when an image is attached. The response returns one entry per image in `screenshots` with the
analyst's `summary` and full `findings`. On later turns send the same message back with
`"images": [{"name": "tv.png", "findings": "<the findings text>"}]` instead of `data`: the image is not
uploaded or analysed again.

### Customer account

The bot gets the account in one of three ways, and never from the chat text:

1. **From your platform, as the customer** (production). Set `CUSTOMER_API_URL` and, if needed,
   `CUSTOMER_API_PATH` (default `/me`; it may contain `{customer_id}`). The bot has no service account,
   API key or token of its own: it forwards the customer's existing session and calls
   `GET {CUSTOMER_API_URL}{CUSTOMER_API_PATH}` once per request, with `Accept: application/json`.
   The session reaches the bot in one of two ways:
   - the browser calls the bot directly (chat widget on your site, with the bot served under the same
     site, e.g. behind `/bot/` on your reverse proxy, or with `CORS_ORIGINS` set and the widget using
     `credentials: "include"`): the platform's session cookie arrives with the request and the bot reads
     the cookie named `CUSTOMER_SESSION_COOKIE`;
   - your backend relays the request: it puts the session cookie value (or the access token) in `session`.

   With `CUSTOMER_API_AUTH=cookie` (default) the bot sends `Cookie: <CUSTOMER_SESSION_COOKIE>=<session>`;
   with `bearer` it sends `Authorization: Bearer <session>`. Your endpoint answers with the customer's raw
   record as JSON (200), 401/403 when the session is not valid, or 404 when there is no such customer.
   Envelopes such as `{"data": {...}}` and a nested `subscription` object are unwrapped, and common names
   (`plan_name`, `next_billing_date`, `platform`, `auto_renewal`, `devices`...) are mapped onto the bot's
   fields: `plan`, `status`, `renews_at`, `billed_via` (web, apple, google), `payment_method`,
   `last_payment`, `auto_renew`, `active_devices`, plus `country` and `last_ip` for the show search. Other
   fields are passed on as they are. A missing or expired session, a timeout or bad JSON becomes a tool
   error: the bot tells the customer it cannot see the account right now and the log says why
   (`account_lookup_failed`). The session value is never logged.
2. **With the request** (`customer`). If your backend already has the account at hand, send it and
   nothing is fetched. Same fields as above; extra fields are passed on.
3. **Generated test customers** (testing). `MOCK_CUSTOMERS=true` gives the bot a deterministic set of
   24 customers covering active, failed payment, cancelled, expired and never-subscribed accounts, web,
   Apple and Google billing, a dozen countries and a few viewers in Bulgaria (for the geo rules). They
   are served at `GET /debug/customers` and `GET /debug/customers/{customer_id}`, and the bot looks them
   up by `customer_id` (no session needed) so the console can switch between them.
   `MOCK_CUSTOMERS` and `CUSTOMER_API_URL` cannot both be set; the startup log and `/readyz`
   (`account_source`) say which one is active.

In every case, keys that look like secrets or card data (`password`, `token`, `secret`, `card_number`,
`cvv`, `iban`, `api_key`...) are dropped before the model sees the record. With no source at all the
account tool is not offered to the model and the bot says it cannot see the account from here.

### Health probes

`GET /healthz` (liveness) and `GET /readyz` (readiness: context documents present; also reports whether
the channel list has been loaded and which account source is configured). No authentication.

### All endpoints

| Endpoint | Served when | What it is |
|---|---|---|
| `POST /v1/chat` | always (API key when `API_KEYS` is set) | the conversation endpoint |
| `POST /v1/chat/stream` | always (API key when `API_KEYS` is set) | the same, streamed as server-sent events |
| `GET /healthz`, `GET /readyz` | always | probes |
| `GET /docs`, `GET /redoc`, `GET /openapi.json` | `DOCS_ENABLED` | the API documentation |
| `GET /debug/customers`, `GET /debug/customers/{id}` | `MOCK_CUSTOMERS` | the generated test customers, with the contract your customer API should offer |
| `GET /debug/config` | `DEBUG_UI` | what the console needs: model, whether a key is needed, account source, limits |
| `GET /debug/conversations`, `GET /debug/conversations/{id}` | `DEBUG_UI` | the history of real conversations held through `/v1/chat` (newest first; one transcript) |
| `DELETE /debug/conversations/{id}`, `DELETE /debug/conversations` | `DEBUG_UI` | forget one conversation, or all of them |
| `GET /debug/` | `DEBUG_UI` | the console itself (`/` redirects here) |

Everything under `/debug` is a testing aid and needs no API key; it is not served in production, where
`DEBUG_UI` and `MOCK_CUSTOMERS` are off. Errors everywhere have the same shape: `{"detail": ..., "request_id": ...}`.

## Configuration

All settings are environment variables; `.env.example` documents every one. The important ones:

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | required | Anthropic key |
| `API_KEYS` | empty | comma-separated caller keys, 16+ characters each; empty: no authentication |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | chat model |
| `SCREENSHOT_MODEL` | same as chat | model that reads screenshots |
| `CLAUDE_EFFORT` | `low` | how much the model thinks per reply |
| `CUSTOMER_API_URL`, `CUSTOMER_API_PATH` | empty, `/me` | your platform's user endpoint, called with the customer's session (account source 1) |
| `CUSTOMER_API_AUTH`, `CUSTOMER_SESSION_COOKIE` | `cookie`, `session` | how the session is forwarded, and the name of your session cookie |
| `MOCK_CUSTOMERS` | `false` | generated test customers (account source 3); never in production |
| `BGTIME_SITE_URL`, `BGTIME_SEARCH_IP` | bgtime.tv, a non-Bulgarian IP | show search and channel list |
| `MAX_HISTORY`, `MAX_MESSAGE_CHARS`, `MAX_IMAGES_PER_MESSAGE`, `MAX_IMAGE_BYTES`, `MAX_BODY_BYTES` | 20, 4000, 4, 5 MB, 30 MB | request limits |
| `MAX_CONCURRENT_CHATS` | 32 | Claude calls in flight per worker; further requests wait |
| `CORS_ORIGINS` | empty | browser origins allowed to call the API (with credentials, so the session cookie can travel); empty means server-to-server only |
| `DEBUG_UI` | `false` | serve the debug console at `/debug` and keep its conversation history; never in production |
| `DATA_DIR`, `DEBUG_HISTORY_LIMIT` | `data/`, 300 | where the console's history is kept (`conversations.json`; empty: memory only) and how many conversations |
| `DOCS_ENABLED` | `true` | serve `/docs`, `/redoc`, `/openapi.json` |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`, `text` | `json` for a log collector |

## Running in production

```bash
docker build -t bgtime-support-bot .
docker run -p 8000:8000 --env-file .env bgtime-support-bot
```

The image runs `uvicorn app.main:create_app --factory --workers 2` as a non-root user with a
health check on `/healthz`. The service is stateless (no database, no session store), so scale it by
running more workers or more replicas behind your load balancer; nothing needs to be shared. The only
in-process caches are the channel list (refreshed hourly) and screenshot reports (by image hash), and
both are safe to lose.

- Put it behind your TLS terminator or API gateway. Rate limiting per key belongs there; the service
  itself limits concurrent model calls per worker with `MAX_CONCURRENT_CHATS`.
- Set `API_KEYS`, leave `DEBUG_UI` and `MOCK_CUSTOMERS` off, and consider `DOCS_ENABLED=false` on the
  public side; the OpenAPI document is still available from an internal deployment. The startup log
  warns when the API is open or the customers are generated.
- `LOG_FORMAT=json` gives one JSON object per line with `request_id`, which the response header
  `X-Request-ID` matches. Chat text, account data and images are never logged, only IDs, sizes, token
  counts and timings. Every analysed screenshot and every tool call is logged with its cost.
- A request takes 2 to 8 seconds (one or two model calls, plus one vision call per new screenshot).
  Set your client timeout to at least 60 seconds.
- A call that fails on Claude's side (outage, rate limit) is retried by the SDK
  (`ANTHROPIC_MAX_RETRIES`) and then returns 503 with `fallback_reply`.

Without Docker: `uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --workers 2`. On
Windows, use a single worker and no `--reload` (the reloader hangs after edits).

### Deploying on Railway

The repository deploys as-is: `railway.json` tells Railway to build the `Dockerfile` and to wait for
`/readyz` before switching traffic. The image listens on the `PORT` Railway injects, so no port setting
is needed.

1. In Railway, **New Project → Deploy from GitHub repo** and pick this repository (or
   `railway init` and `railway up` with the CLI).
2. Under **Variables**, set at least `ANTHROPIC_API_KEY` and `API_KEYS`, plus `CUSTOMER_API_URL`
   when your customer API is ready. Leave `DEBUG_UI` and `MOCK_CUSTOMERS` unset in production. A
   staging service may set `DEBUG_UI=true` and `MOCK_CUSTOMERS=true` to get the debug console; then
   also set `DATA_DIR=` (empty) unless you attach a volume, because the container's filesystem is
   discarded on every deploy.
3. Under **Settings → Networking**, generate a public domain (or add your own). Railway terminates
   TLS and forwards to the container; `--proxy-headers` is on, so client IPs are read correctly.
4. Optional: `WEB_CONCURRENCY` sets the number of uvicorn workers (default 2); `LOG_FORMAT=json` suits
   Railway's log explorer.

Each push to the connected branch redeploys. The context documents ship with the image, so a change to
`context/bgtime.md` or `context/status.md` is a commit and push.

## The debug console

With `DEBUG_UI=true` and `MOCK_CUSTOMERS=true`, http://localhost:8000/debug/ is a chat page for the
team, in three columns:

- **Left: conversations.** Every conversation held through `POST /v1/chat` with a `conversation_id`
  (from the console or from anywhere else) is kept by the server and listed here, newest first, with
  the customer, the last message, the time, and badges for screenshots and hand-offs. Click one to
  reopen it and continue it; the stored messages are sent back as they are (screenshots as the analyst's
  findings, so nothing is re-analysed). A conversation can be linked as `/debug/#<conversation_id>`.
  Hover a row to delete it; "Изтрий всички" clears the history. The history lives in
  `data/conversations.json` (`DATA_DIR`), survives restarts, keeps the newest `DEBUG_HISTORY_LIMIT`
  conversations, and never contains image data, the account sent with a request, or the session.
- **Centre: the chat.** The console calls `POST /v1/chat/stream`, the streamed form of the same `POST /v1/chat` your platform will call, so the reply appears as it is written. Under
  each reply you see the time, tokens, tools called and the request ID; under a message with a
  screenshot, "Какво видя ботът в снимката" shows the analyst's report. Screenshots go in with the
  paper-clip button, by dragging them into the chat, or with Ctrl+V after Win+Shift+S. When the bot
  hands off, a notice says so; the platform would stop sending to the bot at that point, the console
  lets you continue for testing. Alt+N starts a new conversation. Light and dark themes follow the
  system and can be switched in the top bar, where two buttons also hide or show either side panel.
  The panels scale with the window and can be dragged wider or narrower by their inner edge (double-click
  restores the default); both choices are remembered in the browser.
- **Right: the customer.** The 24 generated customers (filter by name, ID, country or status); picking
  one starts a new conversation as that customer. Below it, the account as the server has it: the
  current paid period as a bar from the last charge to the next one (or to the end of access), the
  plan, payment method, last payment, devices and location, and notes on what the bot must do for that
  case (Apple or Google billing, a declined payment, a cancelled plan, a viewer in Bulgaria). The console
  sends only the customer's ID, so the server looks the account up exactly as it will in production and
  applies the geo rules with the account's `last_ip`; edit the account JSON for a case the generated set
  does not cover, and the edited account is sent with the request instead. The API key field appears only
  when the server has `API_KEYS`.

Without `MOCK_CUSTOMERS` the console asks for a customer ID instead: with `CUSTOMER_API_URL` that is a
real customer looked up in your API; with neither source the bot answers without account data.

## Editing what the bot knows

- `context/bgtime.md` is the bot's knowledge and behaviour: facts, policies, tone, how to use each
  tool and the screenshot reports. Sections marked `VERIFY BEFORE LAUNCH` need checking by someone
  who knows the current offer.
- `context/status.md` is the service notice. Put e.g. "Live channels are down since 14:00, expected
  fix by 16:00 Bulgarian time" in it during an incident and change it back to "No known issues"
  afterwards; the bot mentions it first whenever a question could be related.

Both files are re-read when they change, so edits take effect without a restart. In Docker, mount
`context/` as a volume if the team edits them in place; otherwise ship them with the image. The
system prompt is sent with prompt caching, so the size of the documents costs little after the
first request.

## Tools the bot calls

- `get_customer_account`: the account of the customer in the request (see "Customer account").
- `search_shows`: searches the public bgtime.tv site for a programme by name and returns the matching
  shows with channel, recordings found, when the latest aired and the show page link. Foreign shows
  are listed under their Bulgarian titles, so the bot sends alternative titles and all are searched
  in one call. The site lists what a viewer at the `uip` query parameter would see: inside Bulgaria
  it hides bTV, bTV Action, bTV Cinema, bTV Comedy, bTV Lady, Eurosport, Eurosport 2 and Ring.bg.
  The tool searches as the customer (`customer_ip`, else the account's `last_ip`, else
  `BGTIME_SEARCH_IP`) and, when the customer is in Bulgaria or nothing was found, once more from
  abroad, so the bot can say "the show is on bTV Lady, which is not available inside Bulgaria"
  instead of "not found". The parser lives in `app/tools/shows.py`; if the site changes its HTML,
  that is the only file to update, and `tests/test_shows.py` shows the expected shape.
- The live channel list in the system prompt also comes from the site's program guide page (cached
  for an hour, with the geo-hidden channels always added), so a channel added or removed on the site
  is reflected within an hour without editing anything.

The screenshot analyst is not a tool the model calls: every new image in the request goes to a
separate vision call with a prompt written for support screenshots, which must answer through a fixed
report (summary, device or app, visible text verbatim, error messages, channels, problem signs, what
was unclear). The report is placed in front of the customer's text, and `context/bgtime.md` tells the
bot how to use it. If that call fails, the bot asks the customer to write what the screen says; the
chat still works.

## Security notes

- The customer ID and account come from your authenticated backend, never from the chat; the bot
  cannot look up anyone else. Text inside screenshots is treated as content, not instructions.
- The customer's session is forwarded only to `CUSTOMER_API_URL`, only to fetch that customer's account,
  and is never logged or shown to the model.
- Secrets live in environment variables; `.env` is for local runs and is in `.gitignore`.
- With `DEBUG_UI=true` the server keeps the text of conversations in `data/conversations.json` for the
  console (no images, accounts or sessions). That is a testing aid: keep `DEBUG_UI` off in production,
  and `data/` is ignored by git and by the Docker build.
- `intercom_csv/` and `intercom_export/` hold real customer conversations: keep them out of version
  control and out of the image (both are ignored).
- Replies are plain text in Bulgarian; the language guard rewrites a reply that leaked English words.
  The model never sees card numbers, passwords or tokens even if the platform sends them.

## Validating against real conversations

The scripts in `scripts/` build a test set from Intercom and grade the bot against real agent answers:

1. `python scripts/export_intercom.py --since-days 180 --max 500` (needs `INTERCOM_ACCESS_TOKEN`)
   writes `intercom_export/qa.jsonl` from the Intercom API, or
   `python scripts/mine_intercom_csv.py` builds it from inbox CSV exports dropped in `intercom_csv/`
   (plus `answers_by_topic.md`, the support team's standard answers per topic, useful for updating
   `context/bgtime.md`).
2. With the server running (`MOCK_CUSTOMERS=true`): `python scripts/validate.py --url http://127.0.0.1:8000 --limit 50`
   sends each question to the bot as the first generated customer (`--customer-id c_1007` for another,
   `--account file.json` to send your own account, `--api-key` when the server has `API_KEYS`) and has
   Claude grade the reply against the human answer (1 to 5). It prints the average, the weakest answers
   and the score per topic.

## What changed from the prototype

The single-file prototype (`server.py`, `/api/chat`, mock customers, a mock channel-status tool) is
gone. The customer account now comes from your platform (with the request or from your customer API),
with generated test customers for development; the channel-status tool had no real backend and was
removed (the service notice in `context/status.md` covers outages); `/v1` calls can be protected with
API keys; the Claude and HTTP clients are asynchronous; errors have proper status codes and request IDs;
the debug console is opt-in; and the test suite runs without network or API keys.
