"""Where the bot gets the customer's account when the request does not carry it.

In production it always does: your backend sends the account as JSON in the `customer` field of the chat
request, and the bot fetches nothing itself.

Testing: `MockCustomerDirectory` (MOCK_CUSTOMERS=true) holds a generated, deterministic set of
customers that covers the cases the bot must handle: active, suspended (a declined payment), canceled,
ended, never subscribed; billed on the web, through Apple or through Google; watching from a dozen countries, from
Bulgaria and from the United States. The bot looks them up by `customer_id`, and the same records are
served at /debug/customers, so the debug console lists them and can switch between them.
"""
from __future__ import annotations

import copy
import datetime as dt
import random
from typing import Protocol

from .config import Settings


class CustomerDirectory(Protocol):
    name: str

    def knows(self, customer_id: str) -> bool:
        """Whether this ID is one of the directory's customers."""

    async def get(self, customer_id: str) -> dict | None:
        """The account as a JSON object, or None when the customer does not exist."""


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
# applies its geo rules to the IP, so the Bulgarian ones matter most (the bTV channels, Eurosport, Ring.bg
# and Diema Sport hidden).
COUNTRIES = [("DE", 6, "217.160.0."), ("GB", 5, "212.58.244."), ("ES", 4, "80.58.61."), ("IT", 3, "212.216.112."),
             ("GR", 3, "194.219.227."), ("US", 3, "8.8.8."), ("AT", 2, "195.3.96."), ("NL", 2, "194.109.6."),
             ("BE", 2, "195.238.2."), ("FR", 2, "212.27.40."), ("CY", 2, "212.31.96."), ("CH", 1, "195.186.1."),
             ("CA", 1, "64.71.255."), ("SE", 1, "195.67.199."), ("IE", 1, "159.134.0."), ("CZ", 1, "213.46.172."),
             ("BG", 4, "212.5.128.")]

# The plans sold on bgtime.tv (home page price list, checked on 27 November 2026): Стандартен план, and
# Стандартен план + which adds the DiemaXtra package (Diema Sport 1, 2 and 3); each monthly or for 6 months.
# No annual plan, no free trial. Regular prices in EUR (the site also shows them in лв.).
PLANS = {"Standard": {"monthly": 10.99, "6-months": 49.99}, "Standard+": {"monthly": 17.99, "6-months": 79.99}}
# The first month of a new monthly plan is sold at a promotional price that the site changes from visit to
# visit (0.99 to 4.99 EUR for Standard on 27 November 2026); these are the prices one visit showed.
FIRST_MONTH_PROMO = {"Standard": 2.99, "Standard+": 3.99}
# Subscriptions bought in the apps are charged by the store, monthly, at the store's higher price (App Store
# listings, November 2026; Google Play publishes only a price range, so the App Store figures stand in).
STORE_PRICES = {"Standard": 11.99, "Standard+": 20.99}
PERIOD_MONTHS = {"monthly": 1, "6-months": 6}
DEVICES = ["Samsung Smart TV", "LG Smart TV", "Android TV box", "Apple TV", "Amazon Fire TV Stick", "iPhone", "iPad",
           "Android phone", "Android tablet", "Windows PC (browser)", "Mac (browser)", "Chromecast"]
CARD_TYPES = ["visa", "visa", "mastercard", "mastercard", "revolut_pay", "google_pay", "apple_pay"]

# Twelve customers in this order, repeated and shuffled: a balanced mix whatever the count.
# The statuses are the platform's four: active, canceled, suspended, ended. None is a registered customer who
# never subscribed (no plan, no status).
STATUS_MIX = ["active", "active", "active", "suspended", "active", "canceled",
              "active", "active", "ended", "active", None, "active"]


def add_months(day: dt.date, months: int) -> dt.date:
    month = day.month - 1 + months
    year = day.year + month // 12
    month = month % 12 + 1
    last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    return dt.date(year, month, min(day.day, last[month - 1]))


def current_period(started: dt.date, months: int, today: dt.date) -> tuple[dt.date, dt.date]:
    """The paid period that contains `today` for a subscription started on `started`: (paid on, ends on)."""
    period_end = add_months(started, months)
    while period_end <= today:
        period_end = add_months(period_end, months)
    return add_months(period_end, -months), period_end


def pinned_customers(first_id: int, today: dt.date) -> list[dict]:
    """Hand-written customers appended after the generated ones: cases the set must always contain whatever
    the seed. Their IDs continue the generated sequence."""
    iso = dt.date.isoformat
    # A viewer in the United States on Стандартен план +, paying monthly on the website: the case for "do I
    # get the Premier League from here", for a Roku, and for a time zone far from Bulgaria. 73.0.0.0/8 is
    # Comcast, so the IP geolocates to the US. The site search lists every channel for this customer, although
    # some channels do not work in the US (the team's list is in context/bgtime.md).
    started = add_months(today, -8) - dt.timedelta(days=12)
    paid_on, period_end = current_period(started, 1, today)
    us_viewer = {
        "customer_id": f"c_{first_id}",
        "name": "Стефан Караджов",
        "email": "stefan.karadzhov@example.com",
        "country": "US",
        "last_ip": "73.162.0.77",
        "registered_at": iso(started - dt.timedelta(days=1)), "plan": "Standard+", "billing_period": "monthly",
        "status": "active",
        "started_at": iso(started), "renews_at": iso(period_end), "cancelled_at": None, "access_until": None,
        "expired_at": None,
        "billed_via": "web", "payment_method": {"type": "visa", "last4": "4821"}, "auto_renew": True,
        "active_devices": ["Roku", "iPhone", "Samsung Smart TV"],
        "last_payment": {"date": iso(paid_on), "amount_eur": PLANS["Standard+"]["monthly"], "result": "success"},
    }
    return [us_viewer]


def generate_customers(count: int = MOCK_COUNT, seed: int = MOCK_SEED, today: dt.date | None = None) -> list[dict]:
    """A deterministic set of plausible customers: `count` generated ones followed by the hand-written ones
    in `pinned_customers`. Same count and seed: same customers (the dates move with `today`, so renewals
    stay in the future and failures recent)."""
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
        if status is None:
            record["registered_at"] = iso(today - dt.timedelta(days=rng.randint(0, 45)))
            record["active_devices"] = record["active_devices"][:1]
            customers.append(record)
            continue

        plan = rng.choice(list(PLANS))
        billed_via = rng.choice(["web"] * 7 + ["apple"] * 2 + ["google"])
        # the apps sell monthly periods only, at the store price
        period = rng.choice(["monthly", "monthly", "monthly", "6-months"]) if billed_via == "web" else "monthly"
        months = PERIOD_MONTHS[period]
        amount = PLANS[plan][period] if billed_via == "web" else STORE_PRICES[plan]
        if billed_via == "web":
            card = rng.choice(CARD_TYPES)
            payment_method = {"type": card}
            if card in ("visa", "mastercard"):
                payment_method["last4"] = f"{rng.randint(0, 9999):04d}"
        else:
            payment_method = {"type": "app_store" if billed_via == "apple" else "google_play"}
        # about a quarter of the active monthly web customers are still in their first, promotional month
        recent = status == "active" and billed_via == "web" and period == "monthly" and rng.random() < 0.25
        started = today - dt.timedelta(days=rng.randint(2, 27) if recent else rng.randint(12, 900))
        paid_on, period_end = current_period(started, months, today)  # the paid period that contains today
        payment = {"date": iso(paid_on), "amount_eur": amount, "result": "success"}
        if billed_via != "web":
            payment["note"] = f"charged by {'the App Store' if billed_via == 'apple' else 'Google Play'} at the store price"
        elif period == "monthly" and paid_on == started:
            payment.update(amount_eur=FIRST_MONTH_PROMO[plan],
                           note="first month at the promotional price; the regular price applies from the next renewal")
        record.update(plan=plan, billing_period=period, started_at=iso(started), billed_via=billed_via,
                      payment_method=payment_method, registered_at=iso(started - dt.timedelta(days=rng.randint(0, 3))))

        if status == "active":
            record.update(renews_at=iso(period_end), auto_renew=True, last_payment=payment)
        elif status == "suspended":
            # the renewal payment was declined: no access until a payment goes through
            due = today - dt.timedelta(days=rng.randint(0, 5))
            record.update(renews_at=iso(due), auto_renew=True, last_payment={
                "date": iso(due), "amount_eur": amount, "result": "declined",
                "reason": rng.choice(["insufficient_funds", "card_expired", "do_not_honor"])})
        elif status == "canceled":
            # cancelled during the current paid period: access runs until the period ends
            cancelled_on = today - dt.timedelta(days=rng.randint(0, 20))
            record.update(cancelled_at=iso(cancelled_on), access_until=iso(period_end), auto_renew=False,
                          last_payment=payment)
        elif status == "ended":
            expired_on = today - dt.timedelta(days=rng.randint(5, 400))
            record.update(expired_at=iso(expired_on), auto_renew=False, last_payment={
                "date": iso(add_months(expired_on, -months)), "amount_eur": amount, "result": "success"})
        customers.append(record)
    customers.extend(pinned_customers(1001 + count, today))
    return customers


class MockCustomerDirectory:
    """Generated customers, for testing: looked up by customer_id."""

    name = "mock customers"

    def __init__(self, count: int = MOCK_COUNT, seed: int = MOCK_SEED, today: dt.date | None = None):
        self._records = {c["customer_id"]: c for c in generate_customers(count, seed, today)}

    def list(self) -> list[dict]:
        return [copy.deepcopy(c) for c in self._records.values()]

    def knows(self, customer_id: str) -> bool:
        return customer_id in self._records

    async def get(self, customer_id: str) -> dict | None:
        record = self._records.get(customer_id)
        return copy.deepcopy(record) if record else None


def build_directory(settings: Settings) -> CustomerDirectory | None:
    """The test directory when MOCK_CUSTOMERS is on, or None when the account only comes with the request."""
    return MockCustomerDirectory() if settings.mock_customers else None
