from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from commerce.errors import CommerceError
from commerce.eta import estimate_travel_minutes
from guardrails import (
    is_restaurant_open,
    normalize_city,
    normalize_cuisine,
    normalize_veg_filter,
    validate_dish_for_user,
)
from models import Dish, Restaurant, User


def _validate_spice_bound(name: str, value: int | None) -> int | None:
    if value is None:
        return None
    if not (0 <= value <= 5):
        raise CommerceError(
            status_code=422,
            code="INVALID_SPICE_LEVEL",
            message=f"Invalid {name} '{value}'. Must be an integer between 0 and 5.",
        )
    return value


def _serialize_restaurant_summary(
    restaurant: Restaurant,
    travel_minutes: int | None = None,
    now: datetime | None = None,
) -> dict:
    is_open_now, closed_reason = is_restaurant_open(restaurant, now)
    return {
        "id": restaurant.id,
        "name": restaurant.name,
        "city": restaurant.city,
        "cuisine": restaurant.cuisine,
        # Untrusted catalog text: return strictly as plain data.
        "description": restaurant.description,
        "lat": restaurant.lat,
        "lng": restaurant.lng,
        "rating": restaurant.rating,
        "open_hours": restaurant.open_hours,
        "is_open": restaurant.is_open,
        "is_open_now": is_open_now,
        "closed_reason": closed_reason,
        "price_band": restaurant.price_band,
        "travel_minutes": travel_minutes,
    }


def _serialize_dish(dish: Dish, travel_minutes: int | None) -> dict:
    eta_minutes = (
        dish.prep_minutes + travel_minutes if travel_minutes is not None else None
    )
    return {
        "id": dish.id,
        "restaurant_id": dish.restaurant_id,
        "name": dish.name,
        "veg_type": dish.veg_type,
        "jain_friendly": dish.jain_friendly,
        "spice_level": dish.spice_level,
        "allergens": dish.allergens,
        "price": dish.price,
        "prep_minutes": dish.prep_minutes,
        "travel_minutes": travel_minutes,
        "eta_minutes": eta_minutes,
        "rating": dish.rating,
    }


def _dish_matches_filters(
    dish: Dish,
    user: User | None,
    *,
    veg_filter: str | None = None,
    dish_name_filter: str | None = None,
    max_price: int | None = None,
    spice_level: int | None = None,
    min_spice_level: int | None = None,
    max_spice_level: int | None = None,
    enforce_user_guardrails: bool = False,
) -> bool:
    if enforce_user_guardrails and user is not None:
        if validate_dish_for_user(user, dish):
            return False

    if veg_filter == "veg" and dish.veg_type != "veg":
        return False
    if veg_filter == "jain" and (not dish.jain_friendly or dish.veg_type != "veg"):
        return False
    if veg_filter in {"egg", "eggetarian"} and dish.veg_type not in {"veg", "egg"}:
        return False

    if dish_name_filter and dish_name_filter not in dish.name.lower():
        return False
    if max_price is not None and dish.price > max_price:
        return False
    if spice_level is not None and dish.spice_level != spice_level:
        return False
    if min_spice_level is not None and dish.spice_level < min_spice_level:
        return False
    if max_spice_level is not None and dish.spice_level > max_spice_level:
        return False

    return True


def search_catalog(
    db: Session,
    user: User | None = None,
    *,
    city: str | None = None,
    cuisine: str | None = None,
    veg: str | None = None,
    dish_name: str | None = None,
    max_price: int | None = None,
    spice_level: int | None = None,
    min_spice_level: int | None = None,
    max_spice_level: int | None = None,
    min_rating: float | None = None,
    max_eta: int | None = None,
    query: str | None = None,
    open_only: bool = False,
    enforce_user_guardrails: bool = False,
    now: datetime | None = None,
) -> list[dict]:
    """Search restaurants and dishes with strict enum validation and ETA filtering.

    Defaults `city` to `user.city` when omitted.
    When `enforce_user_guardrails=True`, excludes dishes violating the user's diet or allergens.
    Use `min_spice_level=3` for "spicy".
    Note: `min_rating` filters `Restaurant.rating >= min_rating`.
    ETA = `dish.prep_minutes` + estimated travel time from restaurant to user.
    """
    try:
        raw_city = city if (city is not None and city.strip()) else (user.city if user else None)
        target_city = normalize_city(raw_city)
    except ValueError as exc:
        raise CommerceError(status_code=422, code="INVALID_CITY", message=str(exc)) from exc

    try:
        target_cuisine = normalize_cuisine(cuisine)
    except ValueError as exc:
        raise CommerceError(status_code=422, code="INVALID_CUISINE", message=str(exc)) from exc

    try:
        veg_filter = normalize_veg_filter(veg)
    except ValueError as exc:
        raise CommerceError(status_code=422, code="INVALID_VEG_FILTER", message=str(exc)) from exc

    _validate_spice_bound("spice_level", spice_level)
    _validate_spice_bound("min_spice_level", min_spice_level)
    _validate_spice_bound("max_spice_level", max_spice_level)

    stmt = select(Restaurant).options(selectinload(Restaurant.dishes))

    if target_city:
        stmt = stmt.where(func.lower(Restaurant.city) == target_city.lower())
    if target_cuisine:
        stmt = stmt.where(func.lower(Restaurant.cuisine) == target_cuisine.lower())
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)
    if open_only:
        stmt = stmt.where(Restaurant.is_open.is_(True))

    restaurants = db.execute(
        stmt.order_by(Restaurant.rating.desc(), Restaurant.id.asc())
    ).scalars().all()

    user_lat = user.lat if user else None
    user_lng = user.lng if user else None
    dish_name_filter = dish_name.strip().lower() if dish_name and dish_name.strip() else None
    q_filter = query.strip().lower() if query and query.strip() else None

    results: list[dict] = []
    for restaurant in restaurants:
        is_open_now, _ = is_restaurant_open(restaurant, now)
        if open_only and not is_open_now:
            continue

        travel_minutes = estimate_travel_minutes(
            restaurant.lat, restaurant.lng, user_lat, user_lng
        )

        restaurant_matches_query = (
            q_filter is None
            or q_filter in restaurant.name.lower()
            or q_filter in restaurant.cuisine.lower()
        )

        matched_dishes: list[dict] = []
        for dish in restaurant.dishes:
            if not _dish_matches_filters(
                dish,
                user,
                veg_filter=veg_filter,
                dish_name_filter=dish_name_filter,
                max_price=max_price,
                spice_level=spice_level,
                min_spice_level=min_spice_level,
                max_spice_level=max_spice_level,
                enforce_user_guardrails=enforce_user_guardrails,
            ):
                continue

            eta_minutes = dish.prep_minutes + travel_minutes
            if max_eta is not None and eta_minutes > max_eta:
                continue

            if not restaurant_matches_query and q_filter not in dish.name.lower():
                continue

            matched_dishes.append(_serialize_dish(dish, travel_minutes))

        if not matched_dishes:
            continue

        matched_dishes.sort(key=lambda d: (d["eta_minutes"], d["price"], d["id"]))
        entry = _serialize_restaurant_summary(restaurant, travel_minutes=travel_minutes, now=now)
        entry["dishes"] = matched_dishes
        results.append(entry)

    return results


def get_menu(
    db: Session,
    restaurant_id: str,
    user: User | None = None,
    *,
    dish_name: str | None = None,
    max_price: int | None = None,
    spice_level: int | None = None,
    min_spice_level: int | None = None,
    max_spice_level: int | None = None,
    enforce_user_guardrails: bool = False,
    now: datetime | None = None,
) -> dict:
    """Return a restaurant's menu with live open status, ETA, and optional dish filters."""
    _validate_spice_bound("spice_level", spice_level)
    _validate_spice_bound("min_spice_level", min_spice_level)
    _validate_spice_bound("max_spice_level", max_spice_level)

    restaurant = db.execute(
        select(Restaurant)
        .options(selectinload(Restaurant.dishes))
        .where(Restaurant.id == restaurant_id.strip())
    ).scalar_one_or_none()
    if restaurant is None:
        raise CommerceError(
            status_code=404,
            code="RESTAURANT_NOT_FOUND",
            message=f"Restaurant '{restaurant_id}' was not found",
        )

    travel_minutes = estimate_travel_minutes(
        restaurant.lat,
        restaurant.lng,
        user.lat if user else None,
        user.lng if user else None,
    )

    dish_name_filter = dish_name.strip().lower() if dish_name and dish_name.strip() else None

    dishes = [
        d
        for d in sorted(restaurant.dishes, key=lambda item: item.id)
        if _dish_matches_filters(
            d,
            user,
            dish_name_filter=dish_name_filter,
            max_price=max_price,
            spice_level=spice_level,
            min_spice_level=min_spice_level,
            max_spice_level=max_spice_level,
            enforce_user_guardrails=enforce_user_guardrails,
        )
    ]

    menu = _serialize_restaurant_summary(restaurant, travel_minutes=travel_minutes, now=now)
    menu["dishes"] = [_serialize_dish(d, travel_minutes) for d in dishes]
    return menu
