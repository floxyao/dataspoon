import json
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
import psycopg
import redis
from psycopg_pool import ConnectionPool
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

DB = dict(
    host=os.environ["DB_HOST"],
    dbname=os.environ["DB_NAME"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASSWORD"],
)
POOL = ConnectionPool(kwargs=DB, min_size=2, max_size=10, open=True)
MENU_URL = os.environ.get("MENU_URL", "http://menu-api/menu")
QUEUE = "orders:new"
REDIS = redis.Redis(host=os.environ.get("REDIS_HOST", "redis"), port=6379)

_menu_cache = {"ids": set(), "fetched": 0.0}

def connect():
    return POOL.connection()

#def connect():
#    return psycopg.connect(**DB)

def setup_db():
    for _ in range(30):
        try:
            with connect() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS orders (
                        id SERIAL PRIMARY KEY,
                        dish_id INT NOT NULL,
                        quantity INT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    )
                """)
                conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ticket_id TEXT")
            return
        except psycopg.OperationalError:
            time.sleep(2)
    raise RuntimeError("Could not reach Postgres")


def menu_ids():
    # Ask menu-api at most once a minute instead of on every order
    if time.time() - _menu_cache["fetched"] > 60:
        dishes = httpx.get(MENU_URL, timeout=5).json()
        _menu_cache["ids"] = {d["id"] for d in dishes}
        _menu_cache["fetched"] = time.time()
    return _menu_cache["ids"]


@asynccontextmanager
async def lifespan(app):
    setup_db()
    yield


app = FastAPI(lifespan=lifespan)


class OrderIn(BaseModel):
    dish_id: int
    quantity: int = Field(default=1, ge=1, le=20)
    ticket_id: str | None = None
    ordered_at: datetime | None = None


@app.post("/orders", status_code=201)
def create_order(order: OrderIn):
    if order.dish_id not in menu_ids():
        raise HTTPException(400, f"Unknown dish_id {order.dish_id}")
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO orders (dish_id, quantity, ticket_id, created_at) "
            "VALUES (%s, %s, %s, COALESCE(%s::timestamptz, now())) "
            "RETURNING id, created_at",
            (order.dish_id, order.quantity, order.ticket_id, order.ordered_at),
        ).fetchone()
    # Tell the stats worker about the new order
    try:
        REDIS.lpush(QUEUE, json.dumps({"order_id": row[0], "created_at": row[1].isoformat()}))
    except redis.RedisError as e:
        print(f"Warning: could not queue order {row[0]}: {e}", flush=True)
    return {
        "id": row[0],
        "dish_id": order.dish_id,
        "quantity": order.quantity,
        "ticket_id": order.ticket_id,
        "created_at": row[1].isoformat(),
    }


@app.get("/orders")
def list_orders(limit: int = 20):
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, dish_id, quantity, ticket_id, created_at FROM orders "
            "ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return [
        {"id": r[0], "dish_id": r[1], "quantity": r[2], "ticket_id": r[3],
         "created_at": r[4].isoformat()}
        for r in rows
    ]


@app.get("/healthz")
def health():
    return {"ok": True}
