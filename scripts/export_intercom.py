"""Export Bulgarian customer <-> agent conversations from Intercom.

Usage:
    python export_intercom.py --since-days 180 --max 500

Needs INTERCOM_ACCESS_TOKEN in .env (Intercom -> Settings -> Integrations -> Developer Hub ->
your app -> Authentication). Read access to conversations is enough.

Writes to intercom_export/:
    conversations.jsonl  one line per conversation: {"id", "created_at", "turns": [{"role", "text"}]}
    qa.jsonl             one line per first question + first human answer: {"id", "question", "answer"}

Only conversations whose customer messages are mostly Cyrillic are kept. Bot and note parts are
skipped. Emails, phone numbers and long digit runs are redacted before writing.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("INTERCOM_ACCESS_TOKEN")
if not TOKEN:
    sys.exit("Set INTERCOM_ACCESS_TOKEN in .env first.")

API = "https://api.intercom.io"
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Intercom-Version": "2.11",
    "Accept": "application/json",
}
OUT_DIR = Path(__file__).resolve().parent.parent / "intercom_export"  # project root

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
LONG_DIGITS = re.compile(r"\d{8,}")
TAGS = re.compile(r"<[^>]+>")


def redact(text: str) -> str:
    text = EMAIL.sub("[email]", text)
    text = PHONE.sub("[phone]", text)
    text = LONG_DIGITS.sub("[number]", text)
    return text


def clean(html: str | None) -> str:
    if not html:
        return ""
    text = html.replace("</p>", "\n").replace("<br>", "\n").replace("<br/>", "\n")
    text = TAGS.sub("", text)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return redact(re.sub(r"\n{3,}", "\n\n", text).strip())


def is_bulgarian(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 10:
        return False
    cyrillic = sum(1 for c in letters if "Ѐ" <= c <= "ӿ")
    return cyrillic / len(letters) > 0.5


def request(method: str, path: str, **kwargs) -> dict:
    for attempt in range(5):
        r = httpx.request(method, API + path, headers=HEADERS, timeout=60, **kwargs)
        if r.status_code == 429:
            time.sleep(2 ** attempt)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("Intercom kept rate limiting us")


def search_conversations(since: datetime, limit: int):
    """Yield conversation IDs, newest first."""
    body = {
        "query": {
            "operator": "AND",
            "value": [
                {"field": "state", "operator": "=", "value": "closed"},
                {"field": "created_at", "operator": ">", "value": int(since.timestamp())},
            ],
        },
        "pagination": {"per_page": 150},
    }
    seen = 0
    while True:
        page = request("POST", "/conversations/search", json=body)
        for c in page.get("conversations", []):
            yield c["id"]
            seen += 1
            if seen >= limit:
                return
        nxt = page.get("pages", {}).get("next")
        if not nxt:
            return
        body["pagination"]["starting_after"] = nxt["starting_after"]


def conversation_turns(conv: dict) -> list[dict]:
    """Flatten a conversation into [{"role": "user"|"agent", "text": ...}], merging consecutive turns."""
    turns = []
    src = conv.get("source", {})
    author = src.get("author", {}).get("type")
    items = [(author, src.get("body"))]
    for part in conv.get("conversation_parts", {}).get("conversation_parts", []):
        if part.get("part_type") != "comment":
            continue  # skip notes, assignments, closes
        items.append((part.get("author", {}).get("type"), part.get("body")))
    for author, body in items:
        text = clean(body)
        if not text:
            continue
        if author in ("user", "lead", "contact"):
            role = "user"
        elif author == "admin":
            role = "agent"
        else:
            continue  # bots, workflows
        if turns and turns[-1]["role"] == role:
            turns[-1]["text"] += "\n" + text
        else:
            turns.append({"role": role, "text": text})
    return turns


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-days", type=int, default=180)
    ap.add_argument("--max", type=int, default=500, help="max conversations to fetch")
    args = ap.parse_args()

    OUT_DIR.mkdir(exist_ok=True)
    since = datetime.now(timezone.utc) - timedelta(days=args.since_days)
    kept = 0
    with (OUT_DIR / "conversations.jsonl").open("w", encoding="utf-8") as conv_f, \
         (OUT_DIR / "qa.jsonl").open("w", encoding="utf-8") as qa_f:
        for n, cid in enumerate(search_conversations(since, args.max), 1):
            conv = request("GET", f"/conversations/{cid}")
            turns = conversation_turns(conv)
            customer_text = " ".join(t["text"] for t in turns if t["role"] == "user")
            if not turns or turns[0]["role"] != "user" or not is_bulgarian(customer_text):
                continue
            if not any(t["role"] == "agent" for t in turns):
                continue
            created = datetime.fromtimestamp(conv["created_at"], timezone.utc).date().isoformat()
            conv_f.write(json.dumps({"id": cid, "created_at": created, "turns": turns}, ensure_ascii=False) + "\n")
            first_answer = next(t["text"] for t in turns if t["role"] == "agent")
            qa_f.write(json.dumps({"id": cid, "question": turns[0]["text"], "answer": first_answer}, ensure_ascii=False) + "\n")
            kept += 1
            if n % 25 == 0:
                print(f"fetched {n}, kept {kept}", file=sys.stderr)
    print(f"done: fetched up to {args.max}, kept {kept} Bulgarian conversations in {OUT_DIR}")


if __name__ == "__main__":
    main()
