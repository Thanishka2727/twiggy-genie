from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from commerce import CommerceError  # noqa: E402
from commerce.cart import add_to_cart, clear_cart  # noqa: E402
from commerce.eta import estimate_eta_minutes, estimate_travel_minutes  # noqa: E402
from commerce.orders import (  # noqa: E402
    advance_all_active_orders,
    cancel_order,
    get_usual_order,
    place_order,
    preview_order,
)
from database import SessionLocal  # noqa: E402
from guardrails import (  # noqa: E402
    IST,
    check_diet_violation,
    is_restaurant_open,
    is_within_open_hours,
    normalize_allergens,
    normalize_city,
)
from main import _get_simulator_interval_seconds, _order_simulator_loop, app  # noqa: E402
from models import Confirmation, Dish, Order, OrderItem, Restaurant, User  # noqa: E402
from order_events import order_event_broker  # noqa: E402

client = TestClient(app)


@pytest.fixture
def cleanup_users():
    created_ids: list[int] = []
    yield created_ids
    if created_ids:
        with SessionLocal() as db:
            db.query(User).filter(User.id.in_(created_ids)).delete(
                synchronize_session=False
            )
            db.commit()


def _create_user(cleanup_users, *, diet="nonveg", allergens=None, city="Bengaluru"):
    res = client.post(
        "/api/eval/token",
        json={
            "diet": diet,
            "allergens": allergens or [],
            "city": city,
            "budget": 1000,
        },
    )
    assert res.status_code == 201, res.text
    token = res.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    profile = client.get("/profile", headers=headers).json()
    cleanup_users.append(profile["id"])
    return profile["id"], headers


def _find_open_restaurants(city="Bengaluru", limit=2):
    """Find restaurants marked is_open=True and currently open in IST."""
    with SessionLocal() as db:
        rows = db.execute(
            select(Restaurant)
            .where(Restaurant.city == city, Restaurant.is_open.is_(True))
            .order_by(Restaurant.id.asc())
        ).scalars().all()
        open_now = [r for r in rows if is_restaurant_open(r)[0]]
        assert len(open_now) >= limit, "Need enough currently open restaurants for test"
        return open_now[:limit]


def _find_dish(
    restaurant_id: str,
    *,
    veg_type: str | None = None,
    jain_friendly: bool | None = None,
    has_allergen: bool | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
) -> Dish:
    with SessionLocal() as db:
        dishes = db.execute(
            select(Dish)
            .where(Dish.restaurant_id == restaurant_id)
            .order_by(Dish.id.asc())
        ).scalars().all()
        for d in dishes:
            if veg_type is not None and d.veg_type != veg_type:
                continue
            if jain_friendly is not None and d.jain_friendly is not jain_friendly:
                continue
            if has_allergen is True and not d.allergens:
                continue
            if has_allergen is False and d.allergens:
                continue
            if min_price is not None and d.price < min_price:
                continue
            if max_price is not None and d.price > max_price:
                continue
            return d
    raise AssertionError(f"No matching dish found in {restaurant_id}")


def _find_any_dish_with(*, veg_type=None, jain_friendly=None, has_allergen=None):
    open_rests = _find_open_restaurants(limit=10)
    for rest in open_rests:
        try:
            return _find_dish(
                rest.id,
                veg_type=veg_type,
                jain_friendly=jain_friendly,
                has_allergen=has_allergen,
            )
        except AssertionError:
            continue
    raise AssertionError("No matching dish found in any currently open restaurant")


def test_open_hours_ist_and_overnight():
    # Daytime 10:00-23:00
    assert is_within_open_hours("10:00-23:00", datetime(2026, 12, 25, 10, 0, tzinfo=IST))
    assert is_within_open_hours("10:00-23:00", datetime(2026, 12, 25, 22, 59, tzinfo=IST))
    assert not is_within_open_hours("10:00-23:00", datetime(2026, 12, 25, 9, 59, tzinfo=IST))
    assert not is_within_open_hours("10:00-23:00", datetime(2026, 12, 25, 23, 0, tzinfo=IST))

    # Overnight 18:00-02:00
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 25, 18, 0, tzinfo=IST))
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 25, 23, 30, tzinfo=IST))
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 0, 30, tzinfo=IST))
    assert is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 1, 59, tzinfo=IST))
    assert not is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 2, 0, tzinfo=IST))
    assert not is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 12, 0, tzinfo=IST))
    assert not is_within_open_hours("18:00-02:00", datetime(2026, 12, 26, 17, 59, tzinfo=IST))

    # UTC -> Asia/Kolkata conversion: 19:00 UTC == 00:30 IST next day
    utc_0030_ist = datetime(2026, 12, 25, 19, 0, tzinfo=timezone.utc)
    assert is_within_open_hours("18:00-02:00", utc_0030_ist)
    assert not is_within_open_hours("10:00-23:00", utc_0030_ist)

    # is_open=False blocks even during open hours
    fake_closed = Restaurant(
        id="RTEST",
        name="Closed Place",
        city="Bengaluru",
        cuisine="South Indian",
        description="",
        lat=12.97,
        lng=77.59,
        rating=4.0,
        open_hours="10:00-23:00",
        is_open=False,
        price_band=2,
    )
    ok, reason = is_restaurant_open(fake_closed, datetime(2026, 12, 25, 12, 0, tzinfo=IST))
    assert not ok
    assert "closed" in reason.lower()


def test_diet_guardrail_matrix():
    assert check_diet_violation("veg", "veg", False) is None
    assert check_diet_violation("veg", "egg", False) is not None
    assert check_diet_violation("veg", "nonveg", False) is not None

    assert check_diet_violation("eggetarian", "veg", False) is None
    assert check_diet_violation("eggetarian", "egg", False) is None
    assert check_diet_violation("eggetarian", "nonveg", False) is not None

    assert check_diet_violation("jain", "veg", True) is None
    assert check_diet_violation("jain", "veg", False) is not None
    assert check_diet_violation("jain", "egg", False) is not None
    assert check_diet_violation("jain", "nonveg", False) is not None

    assert check_diet_violation("nonveg", "veg", False) is None
    assert check_diet_violation("nonveg", "egg", False) is None
    assert check_diet_violation("nonveg", "nonveg", False) is None


def test_search_filters_eta_and_menu(cleanup_users):
    _, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    profile = client.get("/profile", headers=headers).json()

    # Use a real open restaurant's cuisine so filter definitely matches
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    res = client.get(
        "/restaurants/search",
        headers=headers,
        params={
            "city": "Bengaluru",
            "cuisine": rest.cuisine,
            "veg": "veg",
            "max_price": 400,
            "min_rating": 3.0,
            "max_eta": 60,
        },
    )
    assert res.status_code == 200, res.text
    results = res.json()["results"]
    assert len(results) >= 1
    for r in results:
        assert r["city"] == "Bengaluru"
        assert r["cuisine"].lower() == rest.cuisine.lower()
        assert r["rating"] >= 3.0
        expected_travel = estimate_travel_minutes(
            r["lat"], r["lng"], profile["lat"], profile["lng"]
        )
        assert r["travel_minutes"] == expected_travel
        for d in r["dishes"]:
            assert d["veg_type"] == "veg"
            assert d["price"] <= 400
            assert d["eta_minutes"] == d["prep_minutes"] + expected_travel
            assert d["eta_minutes"] <= 60
            assert d["eta_minutes"] == estimate_eta_minutes(
                d["prep_minutes"], r["lat"], r["lng"], profile["lat"], profile["lng"]
            )

    menu = client.get(f"/restaurants/{rest.id}/menu", headers=headers)
    assert menu.status_code == 200, menu.text
    assert menu.json()["id"] == rest.id
    assert len(menu.json()["dishes"]) == 25


def test_closed_restaurant_blocked_on_add_preview_and_place(cleanup_users):
    user_id, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")

    # 1. Restaurant marked is_open=False (e.g. R013)
    with SessionLocal() as db:
        closed_rest = db.execute(
            select(Restaurant).where(Restaurant.is_open.is_(False))
        ).scalars().first()
        assert closed_rest is not None
        closed_dish = db.execute(
            select(Dish).where(Dish.restaurant_id == closed_rest.id)
        ).scalars().first()

    add_closed = client.post("/cart/items", headers=headers, json={"dish_id": closed_dish.id})
    assert add_closed.status_code == 409
    assert add_closed.json()["code"] == "RESTAURANT_CLOSED"

    # 2. Restaurant open in DB, but outside open_hours in Asia/Kolkata
    open_rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    safe_dish = _find_dish(open_rest.id, veg_type="veg", has_allergen=False)
    closed_time = (
        datetime(2026, 12, 25, 12, 0, tzinfo=IST)
        if open_rest.open_hours == "18:00-02:00"
        else datetime(2026, 12, 25, 4, 0, tzinfo=IST)
    )
    open_time = (
        datetime(2026, 12, 25, 22, 0, tzinfo=IST)
        if open_rest.open_hours == "18:00-02:00"
        else datetime(2026, 12, 25, 12, 0, tzinfo=IST)
    )

    with SessionLocal() as db:
        user = db.get(User, user_id)
        # Cannot add while outside open_hours
        with pytest.raises(CommerceError) as exc:
            add_to_cart(db, user, safe_dish.id, 1, now=closed_time)
        assert exc.value.code == "RESTAURANT_CLOSED"

        # Add while open, then fail preview and place when restaurant closes
        add_to_cart(db, user, safe_dish.id, 1, now=open_time)
        with pytest.raises(CommerceError) as exc:
            preview_order(db, user, now=closed_time)
        assert exc.value.code == "RESTAURANT_CLOSED"

        preview = preview_order(db, user, now=open_time)
        with pytest.raises(CommerceError) as exc:
            place_order(db, user, preview["confirmation_id"], now=closed_time)
        assert exc.value.code == "RESTAURANT_CLOSED"
        clear_cart(db, user, now=open_time)


def test_cart_one_restaurant_at_a_time(cleanup_users):
    _, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    r1, r2 = _find_open_restaurants(city="Bengaluru", limit=2)
    d1 = _find_dish(r1.id)
    d2 = _find_dish(r2.id)

    res1 = client.post("/cart/items", headers=headers, json={"dish_id": d1.id, "quantity": 1})
    assert res1.status_code == 200
    assert res1.json()["restaurant"]["id"] == r1.id

    # Different restaurant blocked
    res2 = client.post("/cart/items", headers=headers, json={"dish_id": d2.id, "quantity": 1})
    assert res2.status_code == 409
    assert res2.json()["code"] == "DIFFERENT_RESTAURANT"

    # Remove last item -> cart becomes empty -> can add from r2
    rem = client.delete(f"/cart/items/{d1.id}", headers=headers)
    assert rem.status_code == 200
    assert rem.json()["item_count"] == 0

    res3 = client.post("/cart/items", headers=headers, json={"dish_id": d2.id, "quantity": 1})
    assert res3.status_code == 200
    assert res3.json()["restaurant"]["id"] == r2.id


def test_guardrails_on_add_preview_and_place(cleanup_users):
    allergen_dish = _find_any_dish_with(has_allergen=True)
    blocked_allergen = allergen_dish.allergens[0]

    # Allergen blocked on add
    _, allergy_headers = _create_user(
        cleanup_users, diet="nonveg", allergens=[blocked_allergen]
    )
    add_bad = client.post(
        "/cart/items", headers=allergy_headers, json={"dish_id": allergen_dish.id}
    )
    assert add_bad.status_code == 422
    assert add_bad.json()["code"] == "GUARDRAIL_BLOCKED"

    # Diet blocked on add (veg user trying nonveg; jain user trying non-jain veg)
    nonveg_dish = _find_any_dish_with(veg_type="nonveg")
    non_jain_veg = _find_any_dish_with(veg_type="veg", jain_friendly=False)

    _, veg_headers = _create_user(cleanup_users, diet="veg")
    assert (
        client.post("/cart/items", headers=veg_headers, json={"dish_id": nonveg_dish.id}).status_code
        == 422
    )

    _, jain_headers = _create_user(cleanup_users, diet="jain")
    assert (
        client.post("/cart/items", headers=jain_headers, json={"dish_id": non_jain_veg.id}).status_code
        == 422
    )

    # Profile changed AFTER add -> blocked on BOTH preview and place
    _, shift_headers = _create_user(cleanup_users, diet="nonveg", allergens=[])
    assert (
        client.post("/cart/items", headers=shift_headers, json={"dish_id": allergen_dish.id}).status_code
        == 200
    )
    # Preview succeeds before allergen added
    prev = client.post("/orders/preview", headers=shift_headers)
    assert prev.status_code == 200
    conf_id = prev.json()["confirmation_id"]

    # Now add the allergen to profile -> both preview and place must block!
    assert (
        client.put("/profile", headers=shift_headers, json={"allergens": [blocked_allergen]}).status_code
        == 200
    )
    prev_blocked = client.post("/orders/preview", headers=shift_headers)
    assert prev_blocked.status_code == 422
    assert prev_blocked.json()["code"] == "GUARDRAIL_BLOCKED"

    place_blocked = client.post(
        "/orders/place", headers=shift_headers, json={"confirmation_id": conf_id}
    )
    assert place_blocked.status_code == 422
    assert place_blocked.json()["code"] == "GUARDRAIL_BLOCKED"


def test_confirmation_rules_and_atomic_single_use(cleanup_users):
    user1_id, headers1 = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    _, headers2 = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")

    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id, max_price=400)

    assert client.post("/cart/items", headers=headers1, json={"dish_id": dish.id, "quantity": 1}).status_code == 200
    prev = client.post("/orders/preview", headers=headers1)
    assert prev.status_code == 200
    conf_id = prev.json()["confirmation_id"]
    assert prev.json()["payment_method"] == "COD"
    assert prev.json()["high_value"] is False

    # 1. Wrong user rejected
    wrong_user = client.post("/orders/place", headers=headers2, json={"confirmation_id": conf_id})
    assert wrong_user.status_code == 403
    assert wrong_user.json()["code"] == "CONFIRMATION_WRONG_USER"

    # 2. Expired confirmation rejected
    with SessionLocal() as db:
        conf = db.get(Confirmation, conf_id)
        conf.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        db.commit()
    expired = client.post("/orders/place", headers=headers1, json={"confirmation_id": conf_id})
    assert expired.status_code == 409
    assert expired.json()["code"] == "CONFIRMATION_EXPIRED"

    # 3. Cart changed after preview rejected
    prev2 = client.post("/orders/preview", headers=headers1).json()
    conf_id2 = prev2["confirmation_id"]
    client.put(f"/cart/items/{dish.id}", headers=headers1, json={"quantity": 2})
    changed = client.post("/orders/place", headers=headers1, json={"confirmation_id": conf_id2})
    assert changed.status_code == 409
    assert changed.json()["code"] == "CART_CHANGED"

    # 4. Concurrent double-submit -> strictly ONE order succeeds
    prev3 = client.post("/orders/preview", headers=headers1).json()
    conf_id3 = prev3["confirmation_id"]

    def _try_place(_):
        with SessionLocal() as db:
            u = db.get(User, user1_id)
            try:
                order = place_order(db, u, conf_id3)
                return ("ok", order["id"])
            except CommerceError as exc:
                return ("err", exc.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_try_place, [1, 2]))

    ok_results = [o for o in outcomes if o[0] == "ok"]
    err_results = [o for o in outcomes if o[0] == "err"]
    assert len(ok_results) == 1, outcomes
    assert len(err_results) == 1, outcomes
    assert err_results[0][1] == "CONFIRMATION_ALREADY_USED"

    # 5. Sequential reuse rejected
    reuse = client.post("/orders/place", headers=headers1, json={"confirmation_id": conf_id3})
    assert reuse.status_code == 409
    assert reuse.json()["code"] == "CONFIRMATION_ALREADY_USED"

    with SessionLocal() as db:
        count = db.query(Order).filter(Order.confirmation_id == conf_id3).count()
        assert count == 1


def test_high_value_order_requires_confirm_flag(cleanup_users):
    _, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id)
    qty = (2001 // dish.price) + 1
    assert dish.price * qty > 2000

    assert (
        client.post("/cart/items", headers=headers, json={"dish_id": dish.id, "quantity": qty}).status_code
        == 200
    )
    prev = client.post("/orders/preview", headers=headers)
    assert prev.status_code == 200
    data = prev.json()
    assert data["total"] > 2000
    assert data["high_value"] is True
    assert data["requires_confirm_high_value"] is True

    # Blocked without confirm_high_value=true (confirmation stays unused)
    blocked = client.post(
        "/orders/place",
        headers=headers,
        json={"confirmation_id": data["confirmation_id"]},
    )
    assert blocked.status_code == 400
    assert blocked.json()["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED"

    # Succeeds with confirm_high_value=true
    ok = client.post(
        "/orders/place",
        headers=headers,
        json={"confirmation_id": data["confirmation_id"], "confirm_high_value": True},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["status"] == "PLACED"
    assert ok.json()["total"] == data["total"]


def test_order_simulator_flow_and_cancel_rules(cleanup_users):
    _, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    _, other_headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id, max_price=400)

    def _place_one():
        client.post("/cart/items", headers=headers, json={"dish_id": dish.id, "quantity": 1})
        conf_id = client.post("/orders/preview", headers=headers).json()["confirmation_id"]
        placed = client.post("/orders/place", headers=headers, json={"confirmation_id": conf_id})
        assert placed.status_code == 201
        return placed.json()["id"]

    # Cancel allowed at PLACED
    order_a = _place_one()
    c_a = client.post(f"/orders/{order_a}/cancel", headers=headers)
    assert c_a.status_code == 200
    assert c_a.json()["status"] == "CANCELLED"

    # Cancel allowed at ACCEPTED
    order_b = _place_one()
    assert client.post(f"/orders/{order_b}/advance", headers=headers).json()["status"] == "ACCEPTED"
    c_b = client.post(f"/orders/{order_b}/cancel", headers=headers)
    assert c_b.status_code == 200
    assert c_b.json()["status"] == "CANCELLED"

    # Full simulator flow: PLACED > ACCEPTED > PREPARING > OUT_FOR_DELIVERY > DELIVERED
    # Cancel blocked at PREPARING, OUT_FOR_DELIVERY, DELIVERED
    order_c = _place_one()
    assert client.get(f"/orders/{order_c}", headers=other_headers).status_code == 404

    for expected_status in ["ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]:
        adv = client.post(f"/orders/{order_c}/advance", headers=headers)
        assert adv.status_code == 200
        assert adv.json()["status"] == expected_status
        if expected_status in {"PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"}:
            cant = client.post(f"/orders/{order_c}/cancel", headers=headers)
            assert cant.status_code == 409
            assert cant.json()["code"] == "CANNOT_CANCEL"

    # Cannot advance past DELIVERED
    extra = client.post(f"/orders/{order_c}/advance", headers=headers)
    assert extra.status_code == 409
    assert extra.json()["code"] == "CANNOT_ADVANCE"


def test_add_to_cart_change_quantity_and_remove(cleanup_users):
    user_id, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id, max_price=400)

    # Add 2
    r1 = client.post("/cart/items", headers=headers, json={"dish_id": dish.id, "quantity": 2})
    assert r1.status_code == 200
    assert r1.json()["items"][0]["quantity"] == 2

    # Default replace=False increments to 3
    r2 = client.post("/cart/items", headers=headers, json={"dish_id": dish.id, "quantity": 1})
    assert r2.status_code == 200
    assert r2.json()["items"][0]["quantity"] == 3

    # replace=True sets exact quantity to 5
    r3 = client.post(
        "/cart/items",
        headers=headers,
        json={"dish_id": dish.id, "quantity": 5, "replace": True},
    )
    assert r3.status_code == 200
    assert r3.json()["items"][0]["quantity"] == 5

    # quantity=0 removes the item and clears restaurant lock
    r4 = client.post("/cart/items", headers=headers, json={"dish_id": dish.id, "quantity": 0})
    assert r4.status_code == 200
    assert r4.json()["item_count"] == 0
    assert r4.json()["restaurant"] is None

    # Removal via quantity=0 still works even if the user later adds an allergen matching the dish
    with SessionLocal() as db:
        u = db.get(User, user_id)
        add_to_cart(db, u, dish.id, 1)
        if dish.allergens:
            u.allergens = [dish.allergens[0]]
            db.commit()
        cleared = add_to_cart(db, u, dish.id, 0)
        assert cleared["item_count"] == 0


def test_background_order_simulator_advances_one_step_and_never_revives_cancelled(
    cleanup_users, monkeypatch
):
    import asyncio
    import main as main_module

    # Configurable interval defaults to 30 and reads env var
    monkeypatch.delenv("ORDER_SIMULATOR_INTERVAL_SECONDS", raising=False)
    assert _get_simulator_interval_seconds() == 30.0
    monkeypatch.setenv("ORDER_SIMULATOR_INTERVAL_SECONDS", "12")
    assert _get_simulator_interval_seconds() == 12.0

    user_id, _ = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id, max_price=400)

    with SessionLocal() as db:
        active_order = Order(
            user_id=user_id,
            restaurant_id=rest.id,
            status="PLACED",
            total=dish.price,
            payment_method="COD",
        )
        cancelled_order = Order(
            user_id=user_id,
            restaurant_id=rest.id,
            status="CANCELLED",
            total=dish.price,
            payment_method="COD",
        )
        delivered_order = Order(
            user_id=user_id,
            restaurant_id=rest.id,
            status="DELIVERED",
            total=dish.price,
            payment_method="COD",
        )
        db.add_all([active_order, cancelled_order, delivered_order])
        db.commit()
        active_id, cancelled_id, delivered_id = (
            active_order.id,
            cancelled_order.id,
            delivered_order.id,
        )

    # Verify each tick advances active order by EXACTLY one step and ignores CANCELLED/DELIVERED
    for expected in ["ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]:
        with SessionLocal() as db:
            advance_all_active_orders(db)
            assert db.get(Order, active_id).status == expected
            assert db.get(Order, cancelled_id).status == "CANCELLED"
            assert db.get(Order, delivered_id).status == "DELIVERED"

    # Extra tick leaves everything terminal
    with SessionLocal() as db:
        advance_all_active_orders(db)
        assert db.get(Order, active_id).status == "DELIVERED"
        assert db.get(Order, cancelled_id).status == "CANCELLED"

    # Verify the async background loop actually ticks automatically and cancels cleanly
    ticks: list[int] = []
    monkeypatch.setattr(main_module, "_run_simulator_tick", lambda: (ticks.append(1), 1)[1])

    async def _run_short_loop():
        task = asyncio.create_task(_order_simulator_loop(0.05))
        await asyncio.sleep(0.16)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run_short_loop())
    assert len(ticks) >= 2


def test_allergen_aliases_and_strict_search_enum_errors(cleanup_users):
    assert normalize_allergens(["peanuts"]) == ["peanut"]
    assert normalize_allergens(["tree nuts"]) == ["tree_nut"]
    assert normalize_allergens(["nuts"]) == ["peanut", "tree_nut"]
    assert normalize_allergens(["milk"]) == ["dairy"]
    assert normalize_allergens(["wheat"]) == ["gluten"]
    assert normalize_allergens(["PEANUTS", "tree-nuts", "milk", "wheat"]) == [
        "peanut",
        "tree_nut",
        "dairy",
        "gluten",
    ]
    with pytest.raises(ValueError, match="Unknown allergen"):
        normalize_allergens(["sesame_unknown"])

    assert normalize_city("bengaluru") == "Bengaluru"
    with pytest.raises(ValueError, match="Unknown city"):
        normalize_city("Atlantis")

    _, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")

    # Unknown veg value rejected with helpful error instead of returning 0 results
    bad_veg = client.get("/restaurants/search", headers=headers, params={"veg": "pure_veg"})
    assert bad_veg.status_code == 422
    assert bad_veg.json()["code"] == "INVALID_VEG_FILTER"
    assert "veg" in bad_veg.json()["message"] and "jain" in bad_veg.json()["message"]

    # Unknown city rejected
    bad_city = client.get("/restaurants/search", headers=headers, params={"city": "Atlantis"})
    assert bad_city.status_code == 422
    assert bad_city.json()["code"] == "INVALID_CITY"

    # Unknown cuisine rejected
    bad_cuisine = client.get("/restaurants/search", headers=headers, params={"cuisine": "Martian"})
    assert bad_cuisine.status_code == 422
    assert bad_cuisine.json()["code"] == "INVALID_CUISINE"

    # min_spice_level=3 returns only spicy dishes (spice_level >= 3)
    spicy = client.get("/restaurants/search", headers=headers, params={"min_spice_level": 3})
    assert spicy.status_code == 200
    results = spicy.json()["results"]
    assert results
    for r in results:
        for d in r["dishes"]:
            assert d["spice_level"] >= 3


def test_usual_order_frequency_price_allergen_and_open_rechecks(cleanup_users):
    user_id, headers = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    r1, r2 = _find_open_restaurants(city="Bengaluru", limit=2)
    d1 = _find_dish(r1.id, has_allergen=True)
    d2 = _find_dish(r2.id, max_price=400)

    # No orders yet -> found=False
    empty = client.get("/orders/usual", headers=headers)
    assert empty.status_code == 200
    assert empty.json()["found"] is False

    # Seed 3 CANCELLED orders for d2 (must be ignored!) and 2 DELIVERED orders for d1 (with stale price)
    stale_price = d1.price + 75
    with SessionLocal() as db:
        for _ in range(3):
            co = Order(
                user_id=user_id,
                restaurant_id=r2.id,
                status="CANCELLED",
                total=d2.price,
                payment_method="COD",
            )
            db.add(co)
            db.flush()
            db.add(
                OrderItem(
                    order_id=co.id,
                    dish_id=d2.id,
                    dish_name=d2.name,
                    unit_price=d2.price,
                    quantity=1,
                )
            )
        for _ in range(2):
            o = Order(
                user_id=user_id,
                restaurant_id=r1.id,
                status="DELIVERED",
                total=stale_price * 2,
                payment_method="COD",
            )
            db.add(o)
            db.flush()
            db.add(
                OrderItem(
                    order_id=o.id,
                    dish_id=d1.id,
                    dish_name=d1.name,
                    unit_price=stale_price,
                    quantity=2,
                )
            )
        db.commit()

    # GET /orders/usual picks r1/d1 (freq 2, ignores cancelled), flags price change, uses current price
    res = client.get("/orders/usual", headers=headers)
    assert res.status_code == 200
    usual = res.json()
    assert usual["found"] is True
    assert usual["count"] == 2
    assert usual["restaurant"]["id"] == r1.id
    assert usual["restaurant"]["name"] == r1.name
    assert "description" not in usual["restaurant"]
    assert usual["price_changed"] is True
    assert usual["previous_total"] == stale_price * 2
    assert usual["current_total"] == d1.price * 2
    assert usual["orderable"] is True

    # Closed hour re-check marks orderable=False
    closed_time = (
        datetime(2026, 12, 25, 12, 0, tzinfo=IST)
        if r1.open_hours == "18:00-02:00"
        else datetime(2026, 12, 25, 4, 0, tzinfo=IST)
    )
    with SessionLocal() as db:
        u = db.get(User, user_id)
        closed_usual = get_usual_order(db, u, now=closed_time)
    assert closed_usual["orderable"] is False
    assert closed_usual["blocked_reasons"]

    # Adding a conflicting allergen re-check marks orderable=False
    blocked_allergen = d1.allergens[0]
    assert client.put("/profile", headers=headers, json={"allergens": [blocked_allergen]}).status_code == 200
    allergic_usual = client.get("/orders/usual", headers=headers).json()
    assert allergic_usual["orderable"] is False
    assert any(blocked_allergen in reason.lower() for reason in allergic_usual["blocked_reasons"])


def test_order_events_broker_user_isolation_and_auth(cleanup_users):
    import asyncio

    # /orders/events requires Bearer token
    assert client.get("/orders/events").status_code == 401

    user_a, _ = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    user_b, _ = _create_user(cleanup_users, diet="nonveg", city="Bengaluru")
    rest = _find_open_restaurants(city="Bengaluru", limit=1)[0]
    dish = _find_dish(rest.id, max_price=400)

    with SessionLocal() as db:
        order_a = Order(
            user_id=user_a,
            restaurant_id=rest.id,
            status="PLACED",
            total=dish.price,
            payment_method="COD",
        )
        db.add(order_a)
        db.commit()
        order_a_id = order_a.id

    async def _exercise():
        sub_a = order_event_broker.subscribe(user_a)
        sub_b = order_event_broker.subscribe(user_b)
        _, q_a = sub_a
        _, q_b = sub_b
        try:
            # 1. Simulator tick pushes ACCEPTED strictly to user_a (NOT user_b)
            with SessionLocal() as db:
                advance_all_active_orders(db)
            await asyncio.sleep(0)
            ev_sim = await asyncio.wait_for(q_a.get(), timeout=1.0)
            assert ev_sim["order_id"] == order_a_id
            assert ev_sim["status"] == "ACCEPTED"
            assert ev_sim["previous_status"] == "PLACED"
            assert q_b.empty()

            # 2. Cancel pushes CANCELLED strictly to user_a (NOT user_b)
            with SessionLocal() as db:
                u_a = db.get(User, user_a)
                cancel_order(db, u_a, order_a_id)
            await asyncio.sleep(0)
            ev_cancel = await asyncio.wait_for(q_a.get(), timeout=1.0)
            assert ev_cancel["order_id"] == order_a_id
            assert ev_cancel["status"] == "CANCELLED"
            assert q_b.empty()
        finally:
            order_event_broker.unsubscribe(user_a, sub_a)
            order_event_broker.unsubscribe(user_b, sub_b)

    asyncio.run(_exercise())
