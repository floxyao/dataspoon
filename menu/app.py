from fastapi import FastAPI

app = FastAPI()

MENU = [
    {"id": 1, "name": "Chicken parm", "category": "Mains", "price": 18.00},
    {"id": 2, "name": "Tacos", "category": "Mains", "price": 14.00},
    {"id": 3, "name": "Beet salad", "category": "Starters", "price": 11.00},
    {"id": 4, "name": "Tomato soup", "category": "Starters", "price": 8.00},
    {"id": 5, "name": "Margarita", "category": "Drinks", "price": 12.00},
]

@app.get("/menu")
def get_menu():
    return MENU

@app.get("/healthz")
def health():
    return {"ok": True}
