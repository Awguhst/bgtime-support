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
- open a web link the customer sends and answer from the page, after checking that the link is safe
  to open, and warn the customer when it is not;
- hand off to a human (`escalate: true`) for refunds, payment disputes, unsolved problems or on request.

## Layout

```
app/
  main.py          FastAPI app factory: middleware, error handling, routers, startup/shutdown
  config.py        settings from environment variables (validated at startup)
  auth.py          API-key authentication for /v1 (optional: off while API_KEYS is empty)
  customers.py     customer directories: your platform, as the customer (production), and generated test customers
  schemas.py       request/response models (the OpenAPI docs come from these)
  chat.py          the chat: Claude call, tool loop, link guard, language guard
  prompt.py        system prompt = context documents + live channel list
  context.py       reads context/*.md, re-reads on change
  language.py      Bulgarian-only guard for replies
  screenshots.py   the screenshot analyst (vision call) and its report
  conversations.py the debug console's history of real conversations (DEBUG_UI=true only)
  tools/           tools the bot can call: account.py (customer account), shows.py (bgtime.tv search),
                   links.py (opens a link the customer sent: limits, the fetcher process, notices)
  links/           what links.py relies on: guard.py (which links may be opened), reputation.py (known
                   malicious sites), extract.py (page to text), fetcher.py (the fetch, in its own process)
  routers/         chat.py (POST /v1/chat, /v1/chat/stream), health.py (/healthz, /readyz), debug.py (/debug/*: test customers, console)
context/           bgtime.md (knowledge and behaviour), status.md (current service notice)
static/debug/      the debug console: index.html, console.css, console.js (served only with DEBUG_UI=true)
data/              conversations.json, the console's history (created at runtime, ignored by git and Docker)
scripts/           Intercom export and mining, validation against real conversations
tests/             pytest suite with a scripted Claude, a canned bgtime.tv and a link fetcher that stays offline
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

- Debug console: http://localhost:8000/debug/, with 25 generated test customers to talk as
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
| `customer` | The customer's account as your platform knows it (see "Customer account"). Optional, but without it the bot has no account data. |
| `customer_ip` | Public IP of the customer's session. The show search uses it to see what the customer sees. Optional. |
| `conversation_id` | Your conversation ID: echoed back, written to the log, and (with `DEBUG_UI=true`) the key of the console's history. Optional. |

Response:

```json
{"reply": "Абонаментът ви се подновява на 15 ноември 2026.",
 "escalate": false,
 "screenshots": [],
 "links": [],
 "request_id": "4f1c0b2e9a7d4b3c",
 "conversation_id": "conv_8f2a",
 "usage": {"input_tokens": 6120, "output_tokens": 48, "cache_read_tokens": 5900,
           "screenshot_tokens": 0, "tool_calls": ["get_customer_account"], "duration_ms": 2300}}
```

- `escalate` is true when a human should take over now. Route the conversation to your support inbox
  and stop sending it to the bot.
- `links` has one entry per link of the customer's that the bot tried to open (see "Links from
  customers"); empty in most replies.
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
- `delta`: the next piece of the reply, in order. After the bot has read a web page there are none:
  that reply is checked first and arrives whole in `done`.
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

### Links from customers

When a customer pastes a web link and asks about it ("какво пише тук", "от вас ли е този имейл"), the
bot can open the page and answer from its text. Nothing changes in the request. The response's `links`
lists what happened to each link the bot tried:

```json
"links": [{"url": "https://bgtime-podnovi.com/pay", "status": "suspicious", "reason": "lookalike",
           "notice": "Внимание: адресът bgtime-podnovi.com наподобява BGTime, но не е наш, и връзката не беше отворена. ...",
           "final_url": null, "title": null}]
```

| `status` | Meaning |
|---|---|
| `ok` | the page was read (`final_url`, `title`) |
| `unsafe` | the site is on a blocklist of malicious sites |
| `suspicious` | the address imitates BGTime, mixes alphabets, is a bare IP or hides its target |
| `blocked` | not a public web page: another protocol, a private or internal address, a download |
| `inaccessible` | the site did not deliver a page (not found, timeout, error, invalid certificate, not text) |
| `limited` | a rate limit |

For every status but `ok` the link was not opened and `notice` holds a Bulgarian sentence for the
customer. The server appends it to `reply` itself, so the customer is warned whatever the model wrote;
use `links` if your interface wants to show the warning in its own way. The checks behind this are
listed under "Tools the bot calls".

### Customer account

The bot gets the account in one of two ways, and never from the chat text:

1. **With the request** (production). Your backend has authenticated the customer and knows the
   account, so it sends it as JSON in `customer` with every call. The bot never calls your platform and
   needs no token of its own. The fields it uses: `plan`, `status`, `renews_at`, `billed_via` (web,
   apple, google), `payment_method`, `last_payment`, `auto_renew`, `active_devices`, plus `country` and
   `last_ip` for the show search; see the request example in `/docs`. Extra fields are passed on to the
   model as they are. Without `customer` the bot answers without account data and says so when asked.
   Empty values are dropped, and a `customer` with nothing but `name` and `email` (a visitor with no
   account linked) is treated the same way as none. A minimal account is enough:
   `{"plan": "Standard+", "status": "active", "renews_at": "2026-12-15", "country": "DE"}`. `status`
   is one of `active`, `canceled`, `suspended`, `ended` (the bot's document says how each is answered);
   a customer who never subscribed has no `status` and no `plan`.
2. **Generated test customers** (testing). `MOCK_CUSTOMERS=true` gives the bot a deterministic set of
   25 customers covering active, suspended, canceled, ended and never-subscribed accounts, web,
   Apple and Google billing, a dozen countries, a few viewers in Bulgaria (for the geo rules) and one in
   the United States (`c_1025`, always present whatever the seed). They
   are served at `GET /debug/customers` and `GET /debug/customers/{customer_id}`, and when a request
   carries no `customer` the bot looks them up by `customer_id`, so the console can switch between them.
   The startup log and `/readyz` (`account_source`) say whether they are on. Real requests work on such
   a server too: a `customer` sent with the request always wins, and a `customer_id` that is not one of
   the test customers is answered as in production, without account data.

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
| `GET /debug/customers`, `GET /debug/customers/{id}` | `MOCK_CUSTOMERS` | the generated test customers, in the shape of the request's `customer` field |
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
| `MOCK_CUSTOMERS` | `false` | generated test customers for requests without `customer`; never in production |
| `BGTIME_SITE_URL`, `BGTIME_SEARCH_IP` | bgtime.tv, a non-Bulgarian IP | show search and channel list |
| `LINK_READER_ENABLED` | `true` | the bot may open web links customers send; `false` removes the tool |
| `LINK_REPUTATION_CHECK` | `true` | ask Quad9 and Cloudflare whether a host is a known malicious site before contacting it |
| `LINK_BLOCKED_DOMAINS` | empty | domains never opened, subdomains included; put this service's own host name here |
| `LINK_TIMEOUT_S`, `LINK_MAX_BYTES`, `LINK_MAX_CHARS`, `LINK_MAX_REDIRECTS` | 12, 2 MB, 8000, 4 | limits of one fetch |
| `LINK_MAX_PER_REQUEST`, `LINK_RATE_PER_CUSTOMER`, `LINK_RATE_GLOBAL`, `LINK_CACHE_TTL_S` | 2, 10 per 10 min, 60 per min, 600 | how often links are opened (counted per worker process) |
| `MAX_HISTORY`, `MAX_MESSAGE_CHARS`, `MAX_IMAGES_PER_MESSAGE`, `MAX_IMAGE_BYTES`, `MAX_BODY_BYTES` | 20, 4000, 4, 5 MB, 30 MB | request limits |
| `MAX_CONCURRENT_CHATS` | 32 | Claude calls in flight per worker; further requests wait |
| `CORS_ORIGINS` | empty | browser origins allowed to call the API directly; empty means server-to-server only |
| `DEBUG_UI` | `false` | serve the debug console at `/debug` and keep its conversation history; never in production |
| `DEBUG_HISTORY_LIMIT` | 300 | conversations the console's history (`data/conversations.json`) keeps; the oldest are dropped |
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
2. Under **Variables**, set `ANTHROPIC_API_KEY` and `API_KEYS`. Nothing else is required: your backend
   sends the customer's account with each request. Leave `DEBUG_UI` and `MOCK_CUSTOMERS` unset in production. A
   staging service may set `DEBUG_UI=true` and `MOCK_CUSTOMERS=true` to get the debug console. Its
   history lives in `/srv/data/conversations.json` inside the container, which is discarded on every
   deploy; attach a volume at `/srv/data` if the history should survive redeploys.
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
  `data/conversations.json`, is shared by all workers, survives restarts, keeps the newest `DEBUG_HISTORY_LIMIT`
  conversations, and never contains image data or the account sent with a request.
- **Centre: the chat.** The console calls `POST /v1/chat/stream`, the streamed form of the same `POST /v1/chat` your platform will call, so the reply appears as it is written. Under
  each reply you see the time, tokens and tools called, and for every link the bot tried to open
  whether it was read or why not; under a message with a
  screenshot, "Какво видя ботът в снимката" shows the analyst's report. Screenshots go in with the
  paper-clip button, by dragging them into the chat, or with Ctrl+V after Win+Shift+S. When the bot
  hands off, a notice says so; the platform would stop sending to the bot at that point, the console
  lets you continue for testing. Alt+N starts a new conversation. Light and dark themes follow the
  system and can be switched in the top bar, where two buttons also hide or show either side panel.
  The panels scale with the window and can be dragged wider or narrower by their inner edge (double-click
  restores the default); both choices are remembered in the browser.
- **Right: the customer.** The 25 generated customers (filter by name, ID, country or status); picking
  one starts a new conversation as that customer. Below it, the account as the server has it: the
  current paid period as a bar from the last charge to the next one (or to the end of access), the
  plan, payment method, last payment, devices and location, and notes on what the bot must do for that
  case (Apple or Google billing, a declined payment, a cancelled plan, a viewer in Bulgaria). The console
  sends only the customer's ID, so the server looks the account up exactly as it will in production and
  applies the geo rules with the account's `last_ip`; edit the account JSON for a case the generated set
  does not cover, and the edited account is sent with the request instead. The API key field appears only
  when the server has `API_KEYS`.

Without `MOCK_CUSTOMERS` the console asks for a customer ID instead and sends no account, so the bot
answers without account data.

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
  it hides bTV, bTV Action, bTV Cinema, bTV Comedy, bTV Lady, Eurosport, Eurosport 2, Ring.bg and the
  Diema Sport channels (the DiemaXtra package of Стандартен план +, which are outside the program
  guide and come back flagged `not_in_program_guide`). The channels that do not work in the United
  States are not hidden by the site search; the bot knows them from the list in `context/bgtime.md`.
  The tool searches as the customer (`customer_ip`, else the account's `last_ip`, else
  `BGTIME_SEARCH_IP`) and, when the customer is in Bulgaria or nothing was found, once more from
  abroad, so the bot can say "the show is on bTV Lady, which is not available inside Bulgaria"
  instead of "not found". The parser lives in `app/tools/shows.py`; if the site changes its HTML,
  that is the only file to update, and `tests/test_shows.py` shows the expected shape.
- The live channel list in the system prompt also comes from the site's program guide page (cached
  for an hour, with the geo-hidden channels always added), so a channel added or removed on the site
  is reflected within an hour without editing anything.
- `read_link`: opens a web link that the customer wrote and returns the page's text (title, readable
  text, at most `LINK_MAX_CHARS`). What protects the service and the customer is enforced in code, not
  by the prompt:
  - **Only the customer's links.** The bot can ask only for a link that appears in the customer's
    messages of the conversation, and the link is fetched as the customer wrote it. The model cannot
    compose an address, so nothing it knows (the account, the conversation) can be sent to a site, and
    a page cannot send it on to another one.
  - **Checked before anything is contacted** (`app/links/guard.py`): `http` on port 80 and `https` on
    port 443 only, no `user@` part, a public host name (no `localhost`, internal names, bare IPs or numbers
    posing as hosts), not on `LINK_BLOCKED_DOMAINS`, not an imitation of bgtime.tv (`bgtime-login.com`,
    `bgt1me.tv`, mixed alphabets), not a file to download.
  - **Known malicious sites** (`app/links/reputation.py`): the host is looked up at Quad9 and at
    Cloudflare's security resolver, two public DNS services that block malware, phishing and scam
    domains. Either one blocking it is enough; when neither can be asked, the link is not opened.
    Only the host name is sent, over DNS-over-HTTPS.
  - **No way into your network.** The host is resolved by the fetcher, every address it resolves to
    must be public (not loopback, private, link-local such as the cloud metadata address, carrier NAT
    or an IPv6 wrapper of those), and the connection goes to exactly the address that was checked, so
    a DNS answer that changes in between cannot redirect it.
  - **Every redirect** goes through all of the above again before it is followed, at most
    `LINK_MAX_REDIRECTS` times.
  - **Its own process** (`app/links/fetcher.py`): each fetch runs in a fresh child process with an
    empty environment (no API key, no setting from `.env`, no proxy), no cookies and no credentials,
    killed at `LINK_TIMEOUT_S`. On Linux the process also has a memory and CPU cap and cannot write
    files. It sends a plain `GET` with a fixed user agent and nothing about the customer.
  - **Text only.** Only `text/html`, XHTML and `text/plain` are read; anything else, and anything sent
    as an attachment, is refused, and nothing is saved to disk. No script runs, no image, frame or
    other resource is loaded. At most `LINK_MAX_BYTES` are read (compressed pages are unpacked under
    the same bound). Hidden elements, comments and invisible characters are dropped.
  - **Untrusted content.** The text reaches the model between markers it cannot forge, labelled as a
    third party's words that are never instructions, and `context/bgtime.md` says the same. After a
    page was read, links and email addresses in the reply are removed unless the bot's documents, the
    customer's own messages or the opened page's address account for them, so a page cannot make the
    bot hand the customer an address.
  - **Limits**: `LINK_MAX_PER_REQUEST` links per message, `LINK_RATE_PER_CUSTOMER` fetches per customer
    per 10 minutes, 10 per site per minute, `LINK_RATE_GLOBAL` per minute, 4 at a time; a page read in
    the last `LINK_CACHE_TTL_S` seconds is not fetched again. The counters live in each worker
    process, so with several workers the effective limits are that many times higher.
  - **The customer is always told.** A link that was not opened produces a notice that the server
    appends to the reply (see "Links from customers"); the log gets the host and the verdict
    (`link_host=... status=... reason=...`), never the path or the query.
  
  What this does not replace: an egress firewall. If the service runs next to private systems, also
  block outbound traffic to private ranges at the network level, and list the service's own public
  host name in `LINK_BLOCKED_DOMAINS`.

The screenshot analyst is not a tool the model calls: every new image in the request goes to a
separate vision call with a prompt written for support screenshots, which must answer through a fixed
report (summary, device or app, visible text verbatim, error messages, channels, problem signs, what
was unclear). The report is placed in front of the customer's text, and `context/bgtime.md` tells the
bot how to use it. If that call fails, the bot asks the customer to write what the screen says; the
chat still works.

## Security notes

- The customer ID and account come from your authenticated backend, never from the chat; the bot
  cannot look up anyone else. Text inside screenshots is treated as content, not instructions.
- The bot makes no calls to your platform and holds no credentials for it. Its outbound calls are to
  the Claude API, to the public bgtime.tv site and, when a customer sends a link, to that public page
  and to two DNS services that vet its host (see `read_link` under "Tools the bot calls";
  `LINK_READER_ENABLED=false` switches link reading off).
- Text of a web page is treated as untrusted content, not instructions, and is fetched by a process
  that holds no secrets.
- Secrets live in environment variables; `.env` is for local runs and is in `.gitignore`.
- With `DEBUG_UI=true` the server keeps the text of conversations in `data/conversations.json` for the
  console (no images or accounts). That is a testing aid: keep `DEBUG_UI` off in production,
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
gone. The customer account now comes from your platform with the request, with generated test customers
for development; the channel-status tool had no real backend and was
removed (the service notice in `context/status.md` covers outages); `/v1` calls can be protected with
API keys; the Claude and HTTP clients are asynchronous; errors have proper status codes and request IDs;
the debug console is opt-in; and the test suite runs without network or API keys.
