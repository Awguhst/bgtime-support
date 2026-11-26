"""Replay exported Intercom questions through the bot and compare with the real human answers.

Usage (server must be running, ideally with MOCK_CUSTOMERS=true):
    python scripts/validate.py --url http://127.0.0.1:8000 --limit 50
    python scripts/validate.py --url ... --api-key <one of API_KEYS>      # when the server has API_KEYS
    python scripts/validate.py --url ... --customer-id c_1007             # another test customer
    python scripts/validate.py --url ... --account my_account.json        # send this account with the request

Reads intercom_export/qa.jsonl, sends each question to POST /v1/chat as one customer (by default the
first generated test customer, looked up by the server by ID as in production), then asks Claude to
grade the bot's answer against the human answer. The bot's account data will not match the real
customer, so judge account-specific answers with care. Writes intercom_export/validation.jsonl and
prints the average score and the weakest answers.
"""
import argparse
import json
import os
import sys
from pathlib import Path

import anthropic
import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=True)
sys.stdout.reconfigure(encoding="utf-8")
MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
client = anthropic.Anthropic()
EXPORT = ROOT / "intercom_export"

JUDGE_PROMPT = """You grade a customer-support chatbot for BGTime.tv (Bulgarian TV abroad).
You get a customer's question, the answer a human agent actually gave, and the chatbot's answer.
The human answer is the reference for facts and tone, but it may contain account details the bot
could not know; do not penalise the bot for missing those. The bot may also add correct details
the human left out (prices, steps); that is fine unless it contradicts the human answer.

The bot was NOT talking to the real customer. It answered as a test account whose data it can read
with a tool; that account is shown below. Any statement that matches the test account (plan,
renewal date, payment method, how it was bought) is a real lookup, not invented information, and
the bot is right to trust its account data over what the customer claims. Judge instead whether
the general guidance in the bot's answer (links, steps, policy) matches the human answer, and
penalise only facts that are neither in the test account nor consistent with the human answer.

Test account the bot was using:
{account}

Score the chatbot's answer from 1 to 5:
5 = as helpful and correct as the human, in natural Bulgarian, short.
4 = correct and helpful, minor wording or length issues.
3 = partly helpful, or asks a reasonable clarifying question instead of answering.
2 = unhelpful, evasive, wrong language, or hands off when the human answered directly.
1 = wrong facts, invented information, or contradicts the human answer.

Reply with JSON only: {"score": <1-5>, "reason": "<one sentence in English>"}

Question:
{question}

Human answer:
{answer}

Chatbot answer:
{bot}"""


def ask_bot(url: str, api_key: str, customer_id: str, account: dict | None, question: str) -> dict:
    body = {"customer_id": customer_id, "messages": [{"role": "user", "content": question}]}
    if account is not None:  # otherwise the server looks the account up by ID
        body["customer"] = account
    r = httpx.post(f"{url}/v1/chat", headers={"X-API-Key": api_key} if api_key else {}, json=body, timeout=120)
    if r.status_code == 401:
        sys.exit("the server needs an API key: pass --api-key or set BOT_API_KEY")
    if r.status_code == 503:  # the model was unreachable: count the fallback as the answer
        data = r.json()
        return {"reply": data["fallback_reply"], "escalate": True}
    r.raise_for_status()
    return r.json()


def judge(question: str, answer: str, bot: str, account: str) -> dict:
    prompt = (JUDGE_PROMPT.replace("{question}", question).replace("{answer}", answer)
              .replace("{bot}", bot).replace("{account}", account))
    resp = client.messages.create(model=MODEL, max_tokens=600, output_config={"effort": "low"},
                                  messages=[{"role": "user", "content": prompt}])
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError):
        return {"score": 0, "reason": f"judge returned no JSON: {text[:80]}"}


def load_account(path: Path) -> tuple[str, dict]:
    """An account file to send with every request: a record, or a list (the first one is used)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    record = data[0] if isinstance(data, list) else data
    customer_id = record.pop("customer_id", "test")
    return customer_id, record


def test_customer(url: str, customer_id: str | None) -> tuple[str, dict]:
    """A generated test customer from the server (MOCK_CUSTOMERS=true): the first one, or the given ID."""
    r = httpx.get(f"{url}/debug/customers", timeout=30)
    if r.status_code != 200:
        sys.exit("the server has no test customers (start it with MOCK_CUSTOMERS=true), or pass --account")
    records = {c["customer_id"]: c for c in r.json()}
    if customer_id and customer_id not in records:
        sys.exit(f"{customer_id} is not one of the test customers: {', '.join(records)}")
    record = dict(records[customer_id] if customer_id else next(iter(records.values())))
    return record.pop("customer_id"), record


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--api-key", default=os.getenv("BOT_API_KEY") or (os.getenv("API_KEYS", "").split(",")[0].strip()),
                    help="an API key of the bot, if it has API_KEYS (default: BOT_API_KEY, else the first of API_KEYS in .env)")
    ap.add_argument("--customer-id", help="which generated test customer to answer as (default: the first)")
    ap.add_argument("--account", type=Path,
                    help="JSON file with an account to send with every request instead (a record, or a list: the first one is used)")
    ap.add_argument("--limit", type=int, default=50)
    args = ap.parse_args()

    src = EXPORT / "qa.jsonl"
    if not src.exists():
        sys.exit(f"{src} not found. Run scripts/export_intercom.py or scripts/mine_intercom_csv.py first.")
    rows = [json.loads(line) for line in src.open(encoding="utf-8")][: args.limit]
    if args.account:
        customer_id, account = load_account(args.account)
        shown = account
    else:
        customer_id, shown = test_customer(args.url, args.customer_id)
        account = None  # the server looks it up by ID
    print(f"answering as {customer_id} ({shown.get('name', '?')}, {shown.get('plan') or 'no plan'}, {shown.get('status')})")
    account_text = json.dumps(shown, ensure_ascii=False, indent=1)

    results = []
    with (EXPORT / "validation.jsonl").open("w", encoding="utf-8") as out:
        for i, row in enumerate(rows, 1):
            bot = ask_bot(args.url, args.api_key, customer_id, account, row["question"])
            verdict = judge(row["question"], row["answer"], bot["reply"], account_text)
            rec = {**row, "bot": bot["reply"], "escalate": bot["escalate"], **verdict}
            results.append(rec)
            out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            print(f"[{i}/{len(rows)}] score {verdict['score']}  {row['question'][:60]!r}")

    scored = [r for r in results if r["score"]]
    if not scored:
        sys.exit("no graded answers")
    avg = sum(r["score"] for r in scored) / len(scored)
    print(f"\naverage score: {avg:.2f} over {len(scored)} questions; "
          f"escalated {sum(r['escalate'] for r in results)}")
    for key in ("question_source", "topic"):  # present when qa.jsonl comes from mine_intercom_csv.py
        groups = {}
        for r in scored:
            if key in r:
                groups.setdefault(r[key], []).append(r["score"])
        for name, scores in sorted(groups.items(), key=lambda kv: sum(kv[1]) / len(kv[1])):
            print(f"  {key}={name}: {sum(scores) / len(scores):.2f} over {len(scores)}")
    print("\nweakest answers:")
    for r in sorted(scored, key=lambda r: r["score"])[:5]:
        print(f"\n--- score {r['score']}: {r['reason']}\nQ: {r['question']}\nHUMAN: {r['answer']}\nBOT: {r['bot']}")


if __name__ == "__main__":
    main()
