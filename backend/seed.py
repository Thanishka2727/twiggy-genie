import json
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from database import Base, SessionLocal, engine
from models import Dish, Restaurant

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
BATCH_SIZE = 500


def _load_json(filename: str) -> list[dict]:
    path = DATA_DIR / filename
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def seed_database() -> None:
    if engine is None or SessionLocal is None:
        raise RuntimeError("DATABASE_URL is not configured in .env")

    # Create all tables defined in models.py if they do not exist yet.
    Base.metadata.create_all(bind=engine)

    # Read dataset files strictly as raw data.
    restaurants_raw = _load_json("restaurants.json")
    dishes_raw = _load_json("dishes.json")

    restaurant_rows = [
        {
            "id": r["id"],
            "name": r["name"],
            "city": r["city"],
            "cuisine": r["cuisine"],
            "description": r["description"],
            "lat": r["lat"],
            "lng": r["lng"],
            "rating": r["rating"],
            "open_hours": r["open_hours"],
            "is_open": r["is_open"],
            "price_band": r["price_band"],
        }
        for r in restaurants_raw
    ]

    dish_rows = [
        {
            "id": d["id"],
            "restaurant_id": d["restaurant_id"],
            "name": d["name"],
            "veg_type": d["veg_type"],
            "jain_friendly": d["jain_friendly"],
            "spice_level": d["spice_level"],
            "allergens": d["allergens"],
            "price": d["price"],
            "prep_minutes": d["prep_minutes"],
            "rating": d["rating"],
        }
        for d in dishes_raw
    ]

    with SessionLocal() as db:
        # Upsert restaurants first (dishes reference restaurants.id).
        r_stmt = insert(Restaurant).values(restaurant_rows)
        r_stmt = r_stmt.on_conflict_do_update(
            index_elements=[Restaurant.id],
            set_={
                "name": r_stmt.excluded.name,
                "city": r_stmt.excluded.city,
                "cuisine": r_stmt.excluded.cuisine,
                "description": r_stmt.excluded.description,
                "lat": r_stmt.excluded.lat,
                "lng": r_stmt.excluded.lng,
                "rating": r_stmt.excluded.rating,
                "open_hours": r_stmt.excluded.open_hours,
                "is_open": r_stmt.excluded.is_open,
                "price_band": r_stmt.excluded.price_band,
            },
        )
        db.execute(r_stmt)

        # Upsert dishes in batches so repeated runs stay safe and fast.
        for start in range(0, len(dish_rows), BATCH_SIZE):
            batch = dish_rows[start : start + BATCH_SIZE]
            d_stmt = insert(Dish).values(batch)
            d_stmt = d_stmt.on_conflict_do_update(
                index_elements=[Dish.id],
                set_={
                    "restaurant_id": d_stmt.excluded.restaurant_id,
                    "name": d_stmt.excluded.name,
                    "veg_type": d_stmt.excluded.veg_type,
                    "jain_friendly": d_stmt.excluded.jain_friendly,
                    "spice_level": d_stmt.excluded.spice_level,
                    "allergens": d_stmt.excluded.allergens,
                    "price": d_stmt.excluded.price,
                    "prep_minutes": d_stmt.excluded.prep_minutes,
                    "rating": d_stmt.excluded.rating,
                },
            )
            db.execute(d_stmt)

        db.commit()

        restaurant_count = db.execute(
            select(func.count()).select_from(Restaurant)
        ).scalar_one()
        dish_count = db.execute(
            select(func.count()).select_from(Dish)
        ).scalar_one()

    print(f"restaurants: {restaurant_count}")
    print(f"dishes: {dish_count}")


if __name__ == "__main__":
    seed_database()
