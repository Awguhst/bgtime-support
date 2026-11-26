"""Where the bot gets the customer's account when the request does not carry it.

Production: `HttpCustomerDirectory` fetches it from your platform *as the customer*. The customer's own
session (the platform's session cookie, or the access token) comes with the chat request and is
forwarded to `GET {CUSTOMER_API_URL}{CUSTOMER_API_PATH}`; the bot has no service account, API key or
token of its own. The endpoint returns the customer's raw record as JSON and the bot keeps what it needs:
plan, status, renewal date, platform (billed_via), payment method, last payment, auto-renewal and
connected devices, plus any other non-secret field (`normalize_account` maps common names onto these).

Testing: `MockCustomerDirectory` (MOCK_CUSTOMERS=true) holds a generated, deterministic set of
customers that covers the cases the bot must handle: active, failed payment, cancelled, expired, never
subscribed; billed on the web, through Apple or through Google; watching from a dozen countries and from
Bulgaria. The same records are served at /debug/customers, so the debug console lists them.
"""
from __future__ import annotations

import copy
import datetime as dt
import random
from typing import Protocol
from urllib.parse import quote

import httpx

from .config import Settings


class DirectoryError(Exception):
    """The directory could not answer. The message is what the model gets as the tool error."""


class CustomerDirectory(Protocol):
    name: str

    async def get(self, customer_id: str, session: str | None) -> dict | None:
        """The account as a JSON object, or None when the customer does not exist."""


# Envelopes a raw user endpoint often wraps the record in, and common names for the fields the bot uses.
ENVELOPE_KEYS = ("data", "result", "user", "customer", "account", "subscriber", "profile")
NESTED_KEYS = ("subscription", "billing", "plan_info")
ALIASES = {
    "subscription_plan": "plan", "plan_name": "plan", "package": "plan", "product": "plan",
    "subscription_status": "status", "state": "status",
    "renewal_date": "renews_at", "renews_on": "renews_at", "next_billing_date": "renews_at",
    "next_payment_date": "renews_at", "next_charge_at": "renews_at", "current_period_end": "renews_at",
    "platform": "billed_via", "store": "billed_via", "payment_platform": "billed_via", "channel": "billed_via",
    "latest_payment": "last_payment", "last_transaction": "last_payment",
    "auto_renewal": "auto_renew", "auto_renewal_enabled": "auto_renew", "autorenew": "auto_renew", "recurring": "auto_renew",
    "devices": "active_devices", "connected_devices": "active_devices", "linked_devices": "active_devices",
    "ip": "last_ip", "last_login_ip": "last_ip", "country_code": "country",
}


def normalize_account(raw: dict) -> dict:
    """A raw user record from your platform, flattened onto the bot's field names. Unknown fields are kept."""
    record = raw
    for _ in range(2):  # {"ok": true, "data": {...}} style envelopes
        inner = [v for k, v in record.items() if k in ENVELOPE_KEYS and isinstance(v, dict)]
        if len(inner) == 1 and len(record) <= 3:
            record = inner[0]
        else:
            break
    flat: dict = {}
    for key, value in record.items():
        if key in NESTED_KEYS and isinstance(value, dict):
            for sub_key, sub_value in value.items():
                flat.setdefault(ALIASES.get(sub_key, sub_key), sub_value)
        else:
            flat.setdefault(ALIASES.get(key, key), value)
    return flat


class HttpCustomerDirectory:
    """Your platform's user endpoint, called with the customer's own session."""

    name = "customer api"

    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http

    def url_for(self, customer_id: str) -> str:
        path = self.settings.customer_api_path.replace("{customer_id}", quote(customer_id, safe=""))
        return self.settings.customer_api_url + path

    def headers_for(self, session: str) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.settings.customer_api_auth == "bearer":
            headers["Authorization"] = f"Bearer {session}"
        else:
            headers["Cookie"] = f"{self.settings.customer_session_cookie}={session}"
        return headers

    async def get(self, customer_id: str, session: str | None) -> dict | None:
        if not session:
            raise DirectoryError("No customer session came with the request, so the account cannot be fetched.")
        try:
            r = await self.http.get(self.url_for(customer_id), headers=self.headers_for(session),
                                    timeout=self.settings.customer_api_timeout_s)
        except httpx.HTTPError as e:
            raise DirectoryError(f"Customer service unavailable: {type(e).__name__}") from e
        if r.status_code in (401, 403):
            raise DirectoryError("The customer's session was not accepted by the customer service (expired or logged out).")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise DirectoryError(f"Customer service returned HTTP {r.status_code}.")
        try:
            data = r.json()
        except ValueError as e:
            raise DirectoryError("Customer service returned invalid JSON.") from e
        if not isinstance(data, dict):
            raise DirectoryError("Customer service did not return a JSON object.")
        return normalize_account(data)


# ---------------------------------------------------------------------------------------------------
# Generated customers for testing
# ---------------------------------------------------------------------------------------------------

MOCK_COUNT = 24
MOCK_SEED = 2026

# (Cyrillic, Latin for the e-mail address)
MALE_NAMES = [("Иван", "ivan"), ("Георги", "georgi"), ("Димитър", "dimitar"), ("Николай", "nikolay"),
              ("Петър", "petar"), ("Стоян", "stoyan"), ("Христо", "hristo"), ("Васил", "vasil"),
              ("Красимир", "krasimir"), ("Александър", "aleksandar"), ("Мартин", "martin"), ("Любомир", "lyubomir")]
FEMALE_NAMES = [("Мария", "maria"), ("Елена", "elena"), ("Десислава", "desislava"), ("Петя", "petya"),
                ("Надежда", "nadezhda"), ("Виктория", "viktoria"), ("Силвия", "silvia"), ("Гергана", "gergana"),
                ("Радостина", "radostina"), ("Теодора", "teodora"), ("Йорданка", "yordanka"), ("Цветелина", "tsvetelina")]
SURNAMES = [("Петров", "petrov"), ("Георгиев", "georgiev"), ("Димитров", "dimitrov"), ("Иванов", "ivanov"),
            ("Стоянов", "stoyanov"), ("Николов", "nikolov"), ("Тодоров", "todorov"), ("Христов", "hristov"),
            ("Колев", "kolev"), ("Маринов", "marinov"), ("Ангелов", "angelov"), ("Попов", "popov"),
            ("Василев", "vasilev"), ("Михайлов", "mihaylov"), ("Атанасов", "atanasov"), ("Йорданов", "yordanov")]

# Where Bulgarians abroad watch from: (country, weight, a public /24 that geolocates there). The site
# applies its geo rules to the IP, so the Bulgarian ones matter most (bTV, Eurosport and Ring.bg hidden).
COUNTRIES = [("DE", 6, "217.160.0."), ("GB", 5, "212.58.244."), ("ES", 4, "80.58.61."), ("IT", 3, "212.216.112."),
             ("GR", 3, "194.219.227."), ("US", 3, "8.8.8."), ("AT", 2, "195.3.96."), ("NL", 2, "194.109.6."),
             ("BE", 2, "195.238.2."), ("FR", 2, "212.27.40."), ("CY", 2, "212.31.96."), ("CH", 1, "195.186.1."),
             ("CA", 1, "64.71.255."), ("SE", 1, "195.67.199."), ("IE", 1, "159.134.0."), ("CZ", 1, "213.46.172."),
             ("BG", 4, "212.5.128.")]

# The plans sold on bgtime.tv/plans (see context/bgtime.md): no annual plan, no free trial.
PLANS = {"Standard": {"monthly": 10.99, "6-months": 49.99}, "Standard+": {"monthly": 17.99, "6-months": 79.99}}
PERIOD_MONTHS = {"monthly": 1, "6-months": 6}
DEVICES = ["Samsung Smart TV", "LG Smart TV", "Android TV box", "Apple TV", "Amazon Fire TV Stick", "iPhone", "iPad",
           "Android phone", "Android tablet", "Windows PC (browser)", "Mac (browser)", "Chromecast"]
CARD_TYPES = ["visa", "visa", "mastercard", "mastercard", "revolut_pay", "google_pay", "apple_pay"]

# Twelve customers in this order, repeated and shuffled: a balanced mix whatever the count.
STATUS_MIX = ["active", "active", "active", "payment_failed", "active", "cancelled",
              "active", "active", "expired", "active", "no_subscription", "active"]


def add_months(day: dt.date, months: int) -> dt.date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return dt.date(year, month, min(day.day, last[month - 1]))


def generate_customers(count: int = MOCK_COUNT, seed: int = MOCK_SEED, today: dt.date | None = None) -> list[dict]:
    """A deterministic set of plausible customers. Same count and seed: same customers (the dates move
    with `today`, so renewals stay in the future and failures recent)."""
    today = today or dt.date.today()
    rng = random.Random(seed)
    statuses = (STATUS_MIX * (count // len(STATUS_MIX) + 1))[:count]
    rng.shuffle(statuses)
    weighted_countries = [c for c in COUNTRIES for _ in range(c[1])]
    iso = dt.date.isoformat
    customers = []
    used_names: set[str] = set()
    for i, status in enumerate(statuses):
        while True:  # distinct full names, so the console list is readable
            female = rng.random() < 0.5
            first, first_lat = rng.choice(FEMALE_NAMES if female else MALE_NAMES)
            sur, sur_lat = rng.choice(SURNAMES)
            if female:
                sur, sur_lat = sur + "а", sur_lat + "a"
            if f"{first} {sur}" not in used_names or len(used_names) >= len(SURNAMES) * len(MALE_NAMES):
                used_names.add(f"{first} {sur}")
                break
        country, _, net = rng.choice(weighted_countries)
        customer_id = f"c_{1001 + i}"
        record = {
            "customer_id": customer_id,
            "name": f"{first} {sur}",
            "email": f"{first_lat}.{sur_lat}{rng.randint(1, 99)}@example.com",
            "country": country,
            "last_ip": f"{net}{rng.randint(1, 254)}",
            "registered_at": None, "plan": None, "billing_period": None, "status": status,
            "started_at": None, "renews_at": None, "cancelled_at": None, "access_until": None, "expired_at": None,
            "billed_via": None, "payment_method": None, "auto_renew": None,
            "active_devices": rng.sample(DEVICES, rng.choice([1, 1, 2, 2, 3])),
            "last_payment": None,
        }
        if status == "no_subscription":
            record["registered_at"] = iso(today - dt.timedelta(days=rng.randint(0, 45)))
            record["active_devices"] = record["active_devices"][:1]
            customers.append(record)
            continue

        plan = rng.choice(list(PLANS))
        period = rng.choice(["monthly", "monthly", "monthly", "6-months"])
        months = PERIOD_MONTHS[period]
        amount = PLANS[plan][period]
        billed_via = rng.choice(["web"] * 7 + ["apple"] * 2 + ["google"])
        if billed_via == "web":
            card = rng.choice(CARD_TYPES)
            payment_method = {"type": card}
            if card in ("visa", "mastercard"):
                payment_method["last4"] = f"{rng.randint(0, 9999):04d}"
        else:
            payment_method = {"type": "app_store" if billed_via == "apple" else "google_play"}
        started = today - dt.timedelta(days=rng.randint(12, 900))
        # the paid periods since the start: the current one ends at `period_end`
        period_end = add_months(started, months)
        while period_end <= today:
            period_end = add_months(period_end, months)
        paid_on = add_months(period_end, -months)
        payment = {"date": iso(paid_on), "amount_eur": amount, "result": "success"}
        record.update(plan=plan, billing_period=period, started_at=iso(started), billed_via=billed_via,
                      payment_method=payment_method, registered_at=iso(started - dt.timedelta(days=rng.randint(0, 3))))

        if status == "active":
            record.update(renews_at=iso(period_end), auto_renew=True, last_payment=payment)
        elif status == "payment_failed":
            due = today - dt.timedelta(days=rng.randint(0, 5))
            record.update(renews_at=iso(due), auto_renew=True, last_payment={
                "date": iso(due), "amount_eur": amount, "result": "declined",
                "reason": rng.choice(["insufficient_funds", "card_expired", "do_not_honor"])})
        elif status == "cancelled":
            # cancelled during the current paid period: access runs until the period ends
            cancelled_on = today - dt.timedelta(days=rng.randint(0, 20))
            record.update(cancelled_at=iso(cancelled_on), access_until=iso(period_end), auto_renew=False,
                          last_payment=payment)
        elif status == "expired":
            expired_on = today - dt.timedelta(days=rng.randint(5, 400))
            record.update(expired_at=iso(expired_on), auto_renew=False, last_payment={
                "date": iso(add_months(expired_on, -months)), "amount_eur": amount, "result": "success"})
        customers.append(record)
    return customers


class MockCustomerDirectory:
    """Generated customers, for testing: looked up by customer_id (the session is not needed)."""

    name = "mock customers"

    def __init__(self, count: int = MOCK_COUNT, seed: int = MOCK_SEED, today: dt.date | None = None):
        self._records = {c["customer_id"]: c for c in generate_customers(count, seed, today)}

    def list(self) -> list[dict]:
        return [copy.deepcopy(c) for c in self._records.values()]

    async def get(self, customer_id: str, session: str | None = None) -> dict | None:
        record = self._records.get(customer_id)
        return copy.deepcopy(record) if record else None


def build_directory(settings: Settings, http: httpx.AsyncClient) -> CustomerDirectory | None:
    """The configured directory, or None when the account can only come with the request."""
    if settings.customer_api_url:
        return HttpCustomerDirectory(settings, http)
    if settings.mock_customers:
        return MockCustomerDirectory()
    return None
