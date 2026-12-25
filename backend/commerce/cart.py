from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from commerce.errors import CommerceError
from guardrails import is_restaurant_open, validate_dish_for_user
from models import Cart, CartItem, Dish, Restaurant, User


def load_cart_with_items(db: Session, user: User) -> Cart | None:
    """Load a user's cart with restaurant, items, and dishes eager-loaded."""
    return db.execute(
        select(Cart)
        .options(
            selectinload(Cart.restaurant),
            selectinload(Cart.items).selectinload(CartItem.dish),
        )
        .where(Cart.user_id == user.id)
    ).scalar_one_or_none()


def get_or_create_cart(db: Session, user: User) -> Cart:
    cart = load_cart_with_items(db, user)
    if cart is None:
        cart = Cart(user_id=user.id, restaurant_id=None)
        db.add(cart)
        db.flush()
        cart = load_cart_with_items(db, user)
    return cart


def build_cart_snapshot(cart: Cart) -> dict:
    """Build a canonical, deterministic cart snapshot used for confirmation checks."""
    items = sorted(cart.items, key=lambda item: item.dish_id)
    snapshot_items = [
        {
            "dish_id": item.dish.id,
            "name": item.dish.name,
            "unit_price": item.dish.price,
            "quantity": item.quantity,
            "line_total": item.dish.price * item.quantity,
        }
        for item in items
    ]
    total = sum(entry["line_total"] for entry in snapshot_items)
    return {
        "restaurant_id": cart.restaurant_id,
        "items": snapshot_items,
        "total": total,
    }


def serialize_cart(
    db: Session,
    user: User,
    *,
    cart: Cart | None = None,
    now: datetime | None = None,
) -> dict:
    if cart is None:
        cart = load_cart_with_items(db, user)

    if cart is None or not cart.items:
        return {
            "restaurant": None,
            "items": [],
            "item_count": 0,
            "total": 0,
            "is_open_now": None,
            "closed_reason": None,
        }

    restaurant = cart.restaurant
    is_open_now, closed_reason = (
        is_restaurant_open(restaurant, now) if restaurant else (False, "Restaurant not found")
    )
    snapshot = build_cart_snapshot(cart)
    return {
        "restaurant": (
            {
                "id": restaurant.id,
                "name": restaurant.name,
                "city": restaurant.city,
                "cuisine": restaurant.cuisine,
                "open_hours": restaurant.open_hours,
                "is_open": restaurant.is_open,
                "is_open_now": is_open_now,
                "closed_reason": closed_reason,
            }
            if restaurant
            else None
        ),
        "items": snapshot["items"],
        "item_count": sum(item["quantity"] for item in snapshot["items"]),
        "total": snapshot["total"],
        "is_open_now": is_open_now,
        "closed_reason": closed_reason,
    }


def get_cart(db: Session, user: User, *, now: datetime | None = None) -> dict:
    return serialize_cart(db, user, now=now)


def add_to_cart(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int = 1,
    *,
    replace: bool = False,
    now: datetime | None = None,
) -> dict:
    """Add, change quantity of, or remove a dish in the user's cart.

    - `quantity == 0`: removes the dish from the cart (even if closed or profile changed).
    - `replace=False` (default): adds `quantity` to the existing item quantity.
    - `replace=True`: sets the item's quantity to exactly `quantity`.
    """
    if quantity < 0:
        raise CommerceError(
            status_code=422,
            code="INVALID_QUANTITY",
            message="Quantity cannot be negative (use 0 to remove an item)",
        )

    cleaned_dish_id = dish_id.strip()

    if quantity == 0:
        cart = load_cart_with_items(db, user)
        if cart is not None:
            existing_item = next((i for i in cart.items if i.dish_id == cleaned_dish_id), None)
            if existing_item is not None:
                db.delete(existing_item)
                db.flush()
                remaining = [i for i in cart.items if i.dish_id != cleaned_dish_id]
                if not remaining:
                    cart.restaurant_id = None
                db.commit()
        return serialize_cart(db, user, now=now)

    dish = db.execute(
        select(Dish)
        .options(selectinload(Dish.restaurant))
        .where(Dish.id == cleaned_dish_id)
    ).scalar_one_or_none()
    if dish is None:
        raise CommerceError(
            status_code=404,
            code="DISH_NOT_FOUND",
            message=f"Dish '{dish_id}' was not found",
        )

    restaurant: Restaurant = dish.restaurant
    is_open_now, closed_reason = is_restaurant_open(restaurant, now)
    if not is_open_now:
        raise CommerceError(
            status_code=409,
            code="RESTAURANT_CLOSED",
            message=closed_reason or "Restaurant is currently closed",
            details={"restaurant_id": restaurant.id, "open_hours": restaurant.open_hours},
        )

    violations = validate_dish_for_user(user, dish)
    if violations:
        raise CommerceError(
            status_code=422,
            code="GUARDRAIL_BLOCKED",
            message="Dish blocked by user diet or allergen guardrails",
            details={"violations": violations},
        )

    cart = get_or_create_cart(db, user)
    if cart.items and cart.restaurant_id and cart.restaurant_id != dish.restaurant_id:
        raise CommerceError(
            status_code=409,
            code="DIFFERENT_RESTAURANT",
            message=(
                f"Your cart already has items from restaurant '{cart.restaurant_id}'. "
                "Clear your cart before adding dishes from another restaurant."
            ),
            details={
                "cart_restaurant_id": cart.restaurant_id,
                "requested_restaurant_id": dish.restaurant_id,
            },
        )

    cart.restaurant_id = dish.restaurant_id
    existing_item = next((i for i in cart.items if i.dish_id == dish.id), None)
    if existing_item is not None:
        existing_item.quantity = quantity if replace else existing_item.quantity + quantity
    else:
        db.add(CartItem(cart_id=cart.id, dish_id=dish.id, quantity=quantity))

    db.commit()
    return serialize_cart(db, user, now=now)


def update_cart_item(
    db: Session,
    user: User,
    dish_id: str,
    quantity: int,
    *,
    now: datetime | None = None,
) -> dict:
    if quantity < 0:
        raise CommerceError(
            status_code=422,
            code="INVALID_QUANTITY",
            message="Quantity cannot be negative",
        )

    cart = load_cart_with_items(db, user)
    if cart is None or not cart.items:
        raise CommerceError(
            status_code=404,
            code="CART_ITEM_NOT_FOUND",
            message=f"Dish '{dish_id}' is not in your cart",
        )

    item = next((i for i in cart.items if i.dish_id == dish_id.strip()), None)
    if item is None:
        raise CommerceError(
            status_code=404,
            code="CART_ITEM_NOT_FOUND",
            message=f"Dish '{dish_id}' is not in your cart",
        )

    if quantity == 0:
        db.delete(item)
        db.flush()
        remaining = [i for i in cart.items if i.dish_id != item.dish_id]
        if not remaining:
            cart.restaurant_id = None
    else:
        violations = validate_dish_for_user(user, item.dish)
        if violations:
            raise CommerceError(
                status_code=422,
                code="GUARDRAIL_BLOCKED",
                message="Dish blocked by user diet or allergen guardrails",
                details={"violations": violations},
            )
        item.quantity = quantity

    db.commit()
    return serialize_cart(db, user, now=now)


def remove_cart_item(
    db: Session,
    user: User,
    dish_id: str,
    *,
    now: datetime | None = None,
) -> dict:
    return update_cart_item(db, user, dish_id, 0, now=now)


def clear_cart(db: Session, user: User, *, now: datetime | None = None) -> dict:
    cart = load_cart_with_items(db, user)
    if cart is not None:
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
        cart.restaurant_id = None
        db.commit()
    return serialize_cart(db, user, now=now)
