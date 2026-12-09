"""DataSpoon stats worker.

Picks up "new order" notes from Redis and keeps daily stats tables in
Postgres up to date: sales per dish, busy hours, and dishes ordered together.
Safe to run as several copies: each day is recounted by one worker at a time.
"""
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import psycopg
import redis

TZ_NAME = os.environ.get("RESTAURANT_TZ", "America/Los_Angeles")
TZ = ZoneInfo(TZ_NAME)
QUEUE = "orders:new"
MENU_URL = os.environ.get("MENU_URL", "http://menu-api/menu")
DB = dict(
    host=os.environ["DB_HOST"],
    dbname=os.environ["DB_NAME"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASSWORD"],
)
REDIS = redis.Redis(host=os.environ.get("REDIS_HOST", "redis"), port=6379,
                    decode_responses=True,
                    socket_connect_timeout=5,   # give up connecting after 5s
                    socket_timeout=15)          # wait longer than brpop's 5s wait


def connect():
    return psycopg.connect(**DB)


def wait_for_orders_table():
    # The orders API creates the orders table, so wait until it exists
    while True:
        try:
            with connect() as conn:
                if conn.execute("SELECT to_regclass('orders')").fetchone()[0]:
                    return
        except psycopg.OperationalError:
            pass
        print("Waiting for Postgres and the orders table...", flush=True)
        time.sleep(3)


def setup_tables():
    with connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dish_daily_stats (
                day DATE, dish_id INT, dish_name TEXT, sold INT,
                PRIMARY KEY (day, dish_id))""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hourly_stats (
                day DATE, hour INT, tickets INT,
                PRIMARY KEY (day, hour))""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS combo_daily_stats (
                day DATE, dish_a INT, dish_b INT, tickets INT,
                PRIMARY KEY (day, dish_a, dish_b))""")


def menu_names():
    while True:
        try:
            dishes = httpx.get(MENU_URL, timeout=5).json()
            return {d["id"]: d["name"] for d in dishes}
        except httpx.HTTPError:
            print("Waiting for menu-api...", flush=True)
            time.sleep(3)


def rebuild_day(day, names):
    """Recount one day from scratch. Safe to run any number of times."""
    p = {"day": day, "tz": TZ_NAME}
    local = "(created_at AT TIME ZONE %(tz)s)"
    with connect() as conn:  # one transaction: commits at the end
        # "Being updated" sign for this day. If another worker holds it,
        # wait here. It is released automatically when this transaction ends.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (int(day.strftime("%Y%m%d")),))

        for table in ("dish_daily_stats", "hourly_stats", "combo_daily_stats"):
            conn.execute(f"DELETE FROM {table} WHERE day = %(day)s", p)

        sold = dict(conn.execute(
            f"SELECT dish_id, SUM(quantity) FROM orders "
            f"WHERE {local}::date = %(day)s GROUP BY dish_id", p).fetchall())
        for dish_id, name in names.items():  # every dish, even with 0 sold
            conn.execute(
                "INSERT INTO dish_daily_stats (day, dish_id, dish_name, sold) "
                "VALUES (%s, %s, %s, %s)", (day, dish_id, name, sold.get(dish_id, 0)))

        conn.execute(f"""
            INSERT INTO hourly_stats (day, hour, tickets)
            SELECT %(day)s, EXTRACT(HOUR FROM {local})::int,
                   COUNT(DISTINCT COALESCE(ticket_id, id::text))
            FROM orders WHERE {local}::date = %(day)s
            GROUP BY EXTRACT(HOUR FROM {local})""", p)

        conn.execute("""
            INSERT INTO combo_daily_stats (day, dish_a, dish_b, tickets)
            SELECT %(day)s, a.dish_id, b.dish_id, COUNT(DISTINCT a.ticket_id)
            FROM orders a
            JOIN orders b ON a.ticket_id = b.ticket_id AND a.dish_id < b.dish_id
            WHERE (a.created_at AT TIME ZONE %(tz)s)::date = %(day)s
            GROUP BY a.dish_id, b.dish_id""", p)


def rebuild_everything(names):
    with connect() as conn:
        days = [r[0] for r in conn.execute(
            "SELECT DISTINCT (created_at AT TIME ZONE %s)::date FROM orders ORDER BY 1",
            (TZ_NAME,)).fetchall()]
    for day in days:
        rebuild_day(day, names)
    print(f"Startup rebuild: {len(days)} days counted", flush=True)


def main():
    wait_for_orders_table()
    setup_tables()
    rebuild_everything(menu_names())

    while True:
        try:
            first = REDIS.brpop(QUEUE, timeout=5)   # wait for a note
            if first is None:
                continue
            notes = [first[1]] + (REDIS.rpop(QUEUE, 500) or [])  # grab a batch
        except redis.TimeoutError:
            continue  # no notes arrived during the wait: normal when it's quiet
        except redis.RedisError as e:
            print(f"Redis problem, retrying: {e}", flush=True)
            time.sleep(3)
            continue

        days = {datetime.fromisoformat(json.loads(n)["created_at"]).astimezone(TZ).date()
                for n in notes}
        names = menu_names()
        for day in sorted(days):
            rebuild_day(day, names)
        print(f"Processed {len(notes)} orders, updated {', '.join(map(str, sorted(days)))}",
              flush=True)


if __name__ == "__main__":
    main()
