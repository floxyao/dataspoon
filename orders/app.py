import os
import time
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

DB = dict(
    host=os.environ["DB_HOST"],
    dbname=os.environ["DB_NAME"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASSWORD"],
)
MENU_URL = os.environ.get("MENU_URL", "http://menu-api/menu")


def connect():
    return psycopg.connect(**DB)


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
            return
        except psycopg.OperationalError:
            time.sleep(2)
    raise RuntimeError("Could not reach Postgres")


@asynccontextmanager
async def lifespan(app):
    setup_db()
    yield


app = FastAPI(lifespan=lifespan)


class OrderIn(BaseModel):
    dish_id: int
    quantity: int = Field(default=1, ge=1, le=20)


@app.post("/orders", status_code=201)
def create_order(order: OrderIn):
    dishes = httpx.get(MENU_URL, timeout=5).json()
    if order.dish_id not in {d["id"] for d in dishes}:
        raise HTTPException(400, f"Unknown dish_id {order.dish_id}")
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO orders (dish_id, quantity) VALUES (%s, %s) "
            "RETURNING id, created_at",
            (order.dish_id, order.quantity),
        ).fetchone()
    return {
        "id": row[0],
        "dish_id": order.dish_id,
        "quantity": order.quantity,
        "created_at": row[1].isoformat(),
    }


@app.get("/orders")
def list_orders(limit: int = 20):
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, dish_id, quantity, created_at FROM orders "
            "ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return [
        {"id": r[0], "dish_id": r[1], "quantity": r[2], "created_at": r[3].isoformat()}
        for r in rows
    ]


@app.get("/healthz")
def health():
    return {"ok": True}
