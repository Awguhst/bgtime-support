"""Mine Intercom inbox CSV exports (one row per conversation, last message only) for the bot.

Usage:
    python mine_intercom_csv.py                       # all *.csv in intercom_csv/
    python mine_intercom_csv.py path/to/export.csv    # specific files

The Intercom inbox export has one row per conversation and the "Activity" column holds only the
LAST message of the thread, so there are no question/answer pairs in the file itself. What it does
contain: ~3000 real agent answers (the agent closed the conversation) and ~3000 real customer
messages (mostly "thanks", some unanswered questions). This script:

1. merges the CSVs, keeps Bulgarian rows, strips quoted-email tails and signatures, redacts
   emails / phones / long numbers / password-reset tokens;
2. has Claude classify every unique message: who wrote it, what kind of message it is, the topic,
   and (for agent answers) the question a customer would have asked;
3. writes to intercom_export/:
     messages.jsonl        every unique message with its classification and count
     answers_by_topic.md   human-readable digest: the agent's standard answers per topic, by count
     questions.jsonl       real customer questions (the customer wrote last)
     qa.jsonl              evaluation set for validate.py: {"question", "answer", "topic", ...}
                           answers are always real agent answers; questions are either real
                           customer questions matched to an answer ("question_source": "real") or
                           written by Claude from the answer ("question_source": "inferred").

Needs ANTHROPIC_API_KEY in .env. Classifying ~3300 unique messages takes a few minutes.
"""
import argparse
import collections
import csv
import glob
import json
import os
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import anthropic
from dotenv import load_dotenv

load_dotenv(override=True)
sys.stdout.reconfigure(encoding="utf-8")
MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
client = anthropic.Anthropic()
HERE = Path(__file__).resolve().parent.parent  # project root
CSV_DIR = HERE / "intercom_csv"
OUT = HERE / "intercom_export"

TOPICS = [
    "registration", "plans_prices", "payment", "cancel_subscription", "renewal_status",
    "apple_google_subscription", "login_password", "channels", "content_missing", "archive_recordings",
    "playback_problem", "devices_apps", "connection_test", "abroad_vpn", "refund", "account_email",
    "screens_profiles", "other",
]
KINDS = ["answer", "clarifying_question", "question", "thanks", "greeting", "status_update", "other"]

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MAILTO = re.compile(r"\s*\(mailto:[^)]*\)")
PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
LONG_DIGITS = re.compile(r"\d{8,}")
RESET_TOKEN = re.compile(r"https?://bgtime\.tv/reset_password/\S+")
SIGNATURE = re.compile(
    r"\s*(Поздрави|Хубав ден|Приятен ден|Лек ден|Хубава вечер|Лека вечер|Приятно гледане)[,!.]?\s*"
    r"(Георги|Христо|Тотьо|Калина)?[.!]?\s*$")
QUOTED_TAIL = re.compile(
    r"(-{3,}\s*Оригинално писмо|-{3,}\s*Original Message|\bOn [^\n]{5,400} wrote:|"
    r"\bНа [^\n]{5,400} написа:|Изпратено от моя|Sent from my|Gmail работи по-добре)", re.I)
UI_NOISE = re.compile(r"^.*• ?\d+ ?(мин|ч|сек|min|h|s)\b.*$|Все още не е видяно", re.M)
CYRILLIC = re.compile(r"[Ѐ-ӿ]")


def clean(text: str) -> str:
    text = text.replace("﻿", "").replace("​", "").replace("\xa0", " ")
    text = text.replace("&amp;", "&").replace("&gt;", ">").replace("&lt;", "<").replace("&nbsp;", " ")
    m = QUOTED_TAIL.search(text)
    if m:
        text = text[: m.start()]
    text = UI_NOISE.sub("", text)
    text = MAILTO.sub("", text)
    text = RESET_TOKEN.sub("https://bgtime.tv/reset", text)
    text = EMAIL.sub("[email]", text)
    text = PHONE.sub("[phone]", text)
    text = LONG_DIGITS.sub("[number]", text)
    text = re.sub(r"https://bgtime\.tv/test(?=[А-я])", "https://bgtime.tv/test ", text)  # "testот"
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    text = SIGNATURE.sub("", text).strip()
    return text


def is_bulgarian(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 3 and sum(1 for c in letters if CYRILLIC.match(c)) / len(letters) > 0.5


def load_rows(paths: list[str]) -> dict[str, dict]:
    rows = {}
    for path in paths:
        with open(path, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                rows[r["Conversation URL"]] = r
    return rows


# ---------------------------------------------------------------- classification

CLASSIFY_PROMPT = """You are analysing the LAST message of closed customer-support chats of BGTime.tv, a service
that streams Bulgarian TV channels to Bulgarians abroad. Support agents (Георги, Христо, Тотьо,
Калина) almost always start with "Здравейте," and write short, formal answers, often with a link.
Customers write more casually, with typos, and often just say thanks.

For each message return a JSON object with:
- "i": the message number
- "role": "agent" | "customer" | "other" (other = newsletters, invoices, spam, system mail)
- "kind": one of {kinds}
    answer = agent gives information or instructions; clarifying_question = agent asks the
    customer something; question = customer asks or reports a problem; status_update = customer
    says it works / does not work; thanks / greeting = that is all the message is
- "topic": one of {topics}
    (registration = how to sign up / trial; plans_prices = plans, prices, promotions; payment =
    paying, cards, failed or missing payments; cancel_subscription = stopping or auto-renewal;
    renewal_status = is my subscription active / renewed / until when; apple_google_subscription =
    subscriptions bought via Apple or Google Play; login_password = login, password reset, email
    validation; channels = which channels exist / channel not offered; content_missing = a show,
    series or recording is missing or removed; archive_recordings = how recordings and the archive
    work; playback_problem = freezing, buffering, black screen, errors; devices_apps = TVs, apps,
    casting, installing; connection_test = the bgtime.tv/test page; abroad_vpn = watching from a
    specific country / VPN; refund = money back; account_email = which email the account is on,
    account mix-ups; screens_profiles = simultaneous devices, profiles, logging out everywhere)
- "generic": true if an agent answer is general information or instructions that would be the
    same for any customer (e.g. "you can cancel here - link", "we do not offer Max Sport");
    false if it depends on this customer's account or situation ("your subscription is cancelled",
    "we see no payment for this email"). Always false for non-agent messages.
- "question": for agent answers only (otherwise ""): the question the customer most likely asked,
    written in Bulgarian in one short sentence, the way a real customer would write it in chat.

Reply with a JSON array only, one object per message, in the same order.

Messages:
{messages}"""


def classify_batch(batch: list[tuple[int, str]]) -> dict[int, dict]:
    listing = "\n\n".join(f"[{i}] {text[:1200]}" for i, text in batch)
    prompt = (CLASSIFY_PROMPT.replace("{kinds}", ", ".join(KINDS)).replace("{topics}", ", ".join(TOPICS))
              .replace("{messages}", listing))
    for attempt in range(3):
        try:
            resp = client.messages.create(model=MODEL, max_tokens=8000, output_config={"effort": "low"},
                                          messages=[{"role": "user", "content": prompt}])
            text = "".join(b.text for b in resp.content if b.type == "text")
            items = json.loads(text[text.index("["):text.rindex("]") + 1])
            out = {}
            for it in items:
                i = int(it["i"])
                out[i] = {
                    "role": it.get("role") if it.get("role") in ("agent", "customer", "other") else "other",
                    "kind": it.get("kind") if it.get("kind") in KINDS else "other",
                    "topic": it.get("topic") if it.get("topic") in TOPICS else "other",
                    "generic": bool(it.get("generic")),
                    "question": (it.get("question") or "").strip(),
                }
            if len(out) >= len(batch) * 0.8:
                return out
        except (anthropic.APIError, ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
            print(f"  batch starting at {batch[0][0]}: attempt {attempt + 1} failed: {e}", file=sys.stderr)
    return {}


def classify_all(texts: list[str], batch_size: int = 25, workers: int = 5) -> list[dict]:
    numbered = list(enumerate(texts))
    batches = [numbered[k:k + batch_size] for k in range(0, len(numbered), batch_size)]
    results = [None] * len(texts)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for out in pool.map(classify_batch, batches):
            for i, v in out.items():
                if 0 <= i < len(results):
                    results[i] = v
            done += 1
            if done % 10 == 0 or done == len(batches):
                print(f"  classified {done}/{len(batches)} batches")
    unclassified = {"role": "other", "kind": "other", "topic": "other", "generic": False, "question": ""}
    return [r or unclassified for r in results]


# ---------------------------------------------------------------- matching real questions to answers

MATCH_PROMPT = """BGTime.tv customer support (Bulgarian TV abroad). Below are real customer questions and the
support team's standard answers on the topic "{topic}". For each question pick the ONE answer that
fully and correctly answers it as written, or null if none of the answers really fits (do not force
a match: a question about a specific account, a specific show, or a problem that needs
investigation usually has no generic answer).

Reply with a JSON array only: [{"q": <question number>, "a": <answer number or null>}, ...]

Answers:
{answers}

Questions:
{questions}"""


def match_questions(topic: str, questions: list[str], answers: list[str]) -> dict[int, int]:
    prompt = (MATCH_PROMPT.replace("{topic}", topic)
              .replace("{answers}", "\n\n".join(f"[{i}] {a[:600]}" for i, a in enumerate(answers)))
              .replace("{questions}", "\n\n".join(f"[{i}] {q[:600]}" for i, q in enumerate(questions))))
    try:
        resp = client.messages.create(model=MODEL, max_tokens=4000, output_config={"effort": "low"},
                                      messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in resp.content if b.type == "text")
        items = json.loads(text[text.index("["):text.rindex("]") + 1])
        return {int(it["q"]): int(it["a"]) for it in items
                if it.get("a") is not None and 0 <= int(it["a"]) < len(answers) and 0 <= int(it["q"]) < len(questions)}
    except (anthropic.APIError, ValueError, KeyError, TypeError, json.JSONDecodeError) as e:
        print(f"  matching for {topic} failed: {e}", file=sys.stderr)
        return {}


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", nargs="*", help="Intercom inbox CSV exports (default: intercom_csv/*.csv)")
    ap.add_argument("--max-inferred", type=int, default=120,
                    help="how many inferred-question pairs to put in qa.jsonl (most frequent answers first)")
    ap.add_argument("--reuse-classification", action="store_true",
                    help="skip the Claude classification and reuse intercom_export/messages.jsonl")
    args = ap.parse_args()
    paths = args.csv or sorted(glob.glob(str(CSV_DIR / "*.csv")))
    if not paths:
        sys.exit(f"no CSV files found; put the Intercom exports in {CSV_DIR}")
    OUT.mkdir(exist_ok=True)

    rows = load_rows(paths)
    print(f"{len(rows)} conversations in {len(paths)} file(s)")

    # unique cleaned texts with counts and conversation ids
    by_text: dict[str, dict] = {}
    for url, r in rows.items():
        text = clean(r["Activity"])
        if not text or not is_bulgarian(text):
            continue
        entry = by_text.setdefault(text, {"count": 0, "ids": [], "last": ""})
        entry["count"] += 1
        entry["ids"].append(url.rsplit("/", 1)[-1])
        entry["last"] = max(entry["last"], r["Last activity"][:10])
    texts = sorted(by_text, key=lambda t: (-by_text[t]["count"], t))
    print(f"{sum(e['count'] for e in by_text.values())} Bulgarian messages, {len(texts)} unique; classifying with {MODEL}")

    if args.reuse_classification:
        messages = [json.loads(line) for line in (OUT / "messages.jsonl").open(encoding="utf-8")]
        print(f"reused {len(messages)} classified messages from {OUT / 'messages.jsonl'}")
    else:
        labels = classify_all(texts)
        messages = []
        for text, lab in zip(texts, labels):
            e = by_text[text]
            messages.append({"text": text, "count": e["count"], "last_activity": e["last"],
                             "conversation_ids": e["ids"][:20], **lab})
        with (OUT / "messages.jsonl").open("w", encoding="utf-8") as f:
            for m in messages:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")

    roles = collections.Counter()
    for m in messages:
        roles[(m["role"], m["kind"])] += m["count"]
    print("messages by role/kind:", dict(roles.most_common()))

    # digest of agent answers per topic
    answers = [m for m in messages if m["role"] == "agent" and m["kind"] == "answer"]
    clarifying = [m for m in messages if m["role"] == "agent" and m["kind"] == "clarifying_question"]
    with (OUT / "answers_by_topic.md").open("w", encoding="utf-8") as f:
        f.write("# What the support team actually answers (from the Intercom export)\n\n")
        f.write("Counts are how many conversations ended with that exact message. `generic` answers hold for\n"
                "any customer; the others depend on the account. Facts here are candidates for context/bgtime.md.\n")
        for topic in TOPICS:
            ta = sorted((m for m in answers if m["topic"] == topic), key=lambda m: -m["count"])
            tc = sorted((m for m in clarifying if m["topic"] == topic), key=lambda m: -m["count"])
            if not ta and not tc:
                continue
            f.write(f"\n## {topic} ({sum(m['count'] for m in ta)} answers, {sum(m['count'] for m in tc)} clarifying questions)\n")
            for m in ta[:40]:
                tag = "generic" if m["generic"] else "account"
                f.write(f"\n- [{m['count']}x, {tag}] {m['text'][:700]}\n")
                if m["question"]:
                    f.write(f"  - likely question: {m['question']}\n")
            if tc:
                f.write("\n  Clarifying questions the agents ask:\n")
                for m in tc[:12]:
                    f.write(f"  - [{m['count']}x] {m['text'][:300]}\n")

    # real customer questions
    questions = sorted((m for m in messages if m["role"] == "customer" and m["kind"] == "question"),
                       key=lambda m: (m["topic"], -m["count"]))
    with (OUT / "questions.jsonl").open("w", encoding="utf-8") as f:
        for m in questions:
            f.write(json.dumps({"question": m["text"], "topic": m["topic"], "count": m["count"],
                                "last_activity": m["last_activity"]}, ensure_ascii=False) + "\n")
    print(f"{len(answers)} unique agent answers, {len(questions)} unique real customer questions")

    # evaluation set: real answers; questions real (matched) or inferred
    qa = []
    seen_answers = set()
    print("matching real customer questions to generic answers per topic")
    for topic in TOPICS:
        tq = [m for m in questions if m["topic"] == topic and len(m["text"]) >= 15]
        ta = sorted((m for m in answers if m["topic"] == topic and m["generic"]), key=lambda m: -m["count"])[:25]
        if not tq or not ta:
            continue
        for k in range(0, len(tq), 40):
            chunk = tq[k:k + 40]
            for qi, ai in match_questions(topic, [m["text"] for m in chunk], [m["text"] for m in ta]).items():
                qa.append({"id": f"real-{len(qa) + 1}", "question": chunk[qi]["text"], "answer": ta[ai]["text"],
                           "topic": topic, "question_source": "real", "answer_count": ta[ai]["count"]})
                seen_answers.add(ta[ai]["text"])
    n_real = len(qa)
    generic = sorted((m for m in answers if m["generic"] and m["question"] and m["text"] not in seen_answers),
                     key=lambda m: -m["count"])
    for m in generic[: args.max_inferred]:
        qa.append({"id": f"inferred-{len(qa) + 1}", "question": m["question"], "answer": m["text"],
                   "topic": m["topic"], "question_source": "inferred", "answer_count": m["count"]})
    random.Random(7).shuffle(qa)  # so that validate.py --limit N gets a mix of topics
    with (OUT / "qa.jsonl").open("w", encoding="utf-8") as f:
        for rec in qa:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"qa.jsonl: {len(qa)} pairs ({n_real} with real customer questions, {len(qa) - n_real} inferred)")
    print(f"written to {OUT}")


if __name__ == "__main__":
    main()
