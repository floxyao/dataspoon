#!/usr/bin/env python3
"""DataSpoon order simulator: fake customers with patterns built in.

Planted patterns (the answer key):
  1. Chicken parm is the best seller, especially on weekends.
  2. Tacos sell about twice as much on Tuesdays.
  3. About 70% of taco tickets also include a margarita.
  4. Nobody orders the beet salad.
  5. Friday 7-8pm is the busiest hour of the week.

Modes:
  backfill (default)  weeks of past orders, fast
  --live              real-time orders following restaurant hours
  --rush              dinner rush load test: many customers at once
"""
import argparse
import json
import random
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")  # the restaurant's local time
CHICKEN_PARM, TACOS, BEET_SALAD, TOMATO_SOUP, MARGARITA = 1, 2, 3, 4, 5


def dish_weights(day):
    w = {CHICKEN_PARM: 3.0, TACOS: 2.0, TOMATO_SOUP: 1.0, MARGARITA: 0.8, BEET_SALAD: 0.0}
    if day.weekday() == 1:   # Tuesday
        w[TACOS] *= 2
    if day.weekday() >= 5:   # Saturday, Sunday
        w[CHICKEN_PARM] *= 1.6
    return w


def base_tickets(day, hour):
    """Average tickets in this hour. 0 means the restaurant is closed."""
    if hour in (11, 12, 13):          # lunch
        base = 6
    elif hour in (17, 18, 19, 20):    # dinner
        base = 9
    elif 11 <= hour <= 21:            # quieter open hours
        base = 3
    else:                             # closed
        return 0
    if day.weekday() == 4 and hour == 19:   # Friday 7-8pm rush
        base *= 2.5
    return base


def tickets_this_hour(day, hour):
    base = base_tickets(day, hour)
    if base == 0:
        return 0
    return max(0, round(random.gauss(base, base * 0.25)))


def make_ticket(day):
    dishes, weights = zip(*dish_weights(day).items())
    items = {}
    for dish in random.choices(dishes, weights, k=random.choice([1, 1, 2, 2, 3])):
        items[dish] = items.get(dish, 0) + 1
    if TACOS in items:  # the taco + margarita combo, 70% of the time
        items.pop(MARGARITA, None)
        if random.random() < 0.7:
            items[MARGARITA] = items[TACOS]
    return items


def post_order(url, dish_id, quantity, ticket_id, when):
    body = json.dumps({
        "dish_id": dish_id,
        "quantity": quantity,
        "ticket_id": ticket_id,
        "ordered_at": when.isoformat() if when else None,
    }).encode()
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


def backfill(url, days):
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    sent = 0
    for days_back in range(days, 0, -1):
        day = today - timedelta(days=days_back)
        for hour in range(24):
            for _ in range(tickets_this_hour(day, hour)):
                when = day + timedelta(hours=hour, minutes=random.randint(0, 59))
                ticket = str(uuid.uuid4())
                for dish, qty in make_ticket(day).items():
                    post_order(url, dish, qty, ticket, when)
                    sent += 1
        print(f"{day:%a %b %d}: done ({sent} orders so far)")
    print(f"Backfill complete: {sent} orders over {days} days.")


def live(url, speed):
    print(f"Live mode at {speed}x normal traffic. Press Control+C to stop.")
    while True:
        now = datetime.now(TZ)
        per_hour = base_tickets(now, now.hour) * speed
        if per_hour == 0:
            print(f"{now:%H:%M}  restaurant closed, checking again in a minute")
            time.sleep(60)
            continue
        ticket = str(uuid.uuid4())
        items = make_ticket(now)
        for dish, qty in items.items():
            post_order(url, dish, qty, ticket, None)
        print(f"{now:%H:%M:%S}  ticket {ticket[:8]}  {items}")
        time.sleep(random.expovariate(per_hour / 3600))


def rush(url, customers, minutes):
    print(f"Dinner rush: {customers} customers ordering nonstop for {minutes} minute(s).",
          flush=True)
    deadline = time.time() + minutes * 60
    counts = {"orders": 0, "errors": 0}
    lock = threading.Lock()

    def customer():
        while time.time() < deadline:
            ticket = str(uuid.uuid4())
            for dish, qty in make_ticket(datetime.now(TZ)).items():
                try:
                    post_order(url, dish, qty, ticket, None)
                    with lock:
                        counts["orders"] += 1
                except Exception:
                    with lock:
                        counts["errors"] += 1
                    time.sleep(0.5)  # back off briefly if the API struggles

    threads = [threading.Thread(target=customer, daemon=True) for _ in range(customers)]
    for t in threads:
        t.start()
    start, last = time.time(), 0
    while any(t.is_alive() for t in threads):
        time.sleep(10)
        with lock:
            total, errors = counts["orders"], counts["errors"]
        print(f"{int(time.time() - start):>4}s  orders sent: {total}  "
              f"(~{(total - last) * 6}/min)  errors: {errors}", flush=True)
        last = total
    print(f"Rush complete: {counts['orders']} orders in {minutes} minute(s), "
          f"{counts['errors']} errors.", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="DataSpoon order simulator")
    p.add_argument("--url", default="http://localhost:8081/orders")
    p.add_argument("--days", type=int, default=14, help="days of history to backfill")
    p.add_argument("--live", action="store_true", help="send orders in real time")
    p.add_argument("--speed", type=float, default=1,
                   help="live mode traffic multiplier (1 = normal, 10 = 10x busier)")
    p.add_argument("--rush", action="store_true", help="dinner rush load test")
    p.add_argument("--customers", type=int, default=20,
                   help="rush mode: customers ordering at the same time")
    p.add_argument("--minutes", type=float, default=3, help="rush mode: how long")
    p.add_argument("--seed", type=int, help="same seed = same fake data")
    args = p.parse_args()
    if args.seed is not None:
        random.seed(args.seed)
    if args.rush:
        rush(args.url, args.customers, args.minutes)
    elif args.live:
        live(args.url, args.speed)
    else:
        backfill(args.url, args.days)