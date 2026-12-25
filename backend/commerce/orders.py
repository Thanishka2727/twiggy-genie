from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, selectinload

from commerce.cart import build_cart_snapshot, load_cart_with_items
from commerce.errors import CommerceError
from guardrails import (
    CONFIRMATION_TTL_MINUTES,
    HIGH_VALUE_THRESHOLD,
    is_restaurant_open,
    requires_high_value_confirmation,
    validate_dish_for_user,
)
from models import CartItem, Confirmation, Order, OrderItem, Restaurant, User

ORDER_FLOW = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
NEXT_STATUS = {
    "PLACED": "ACCEPTED",
    "ACCEPTED": "PREPARING",
    "PREPARING": "OUT_FOR_DELIVERY",
    "OUT_FOR_DELIVERY": "DELIVERED",
}
CANCELLABLE_STATUSES = {"PLACED", "ACCEPTED"}


def _to_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _check_cart_guardrails(user: User, cart_items: list[CartItem]) -> None:
    violations: list[dict] = []
    for item in cart_items:
        violations.extend(validate_dish_for_user(user, item.dish))
    if violations:
        raise CommerceError(
            status_code=422,
            code="GUARDRAIL_BLOCKED",
            message="Cart contains dishes blocked by user diet or allergen guardrails",
            details={"violations": violations},
        )


def _serialize_order(order: Order) -> dict:
    restaurant = order.restaurant
    return {
        "id": order.id,
        "user_id": order.user_id,
        "restaurant": (
            {
                "id": restaurant.id,
                "name": restaurant.name,
                "city": restaurant.city,
                "cuisine": restaurant.cuisine,
            }
            if restaurant
            else {"id": order.restaurant_id}
        ),
        "confirmation_id": order.confirmation_id,
        "status": order.status,
        "total": order.total,
        "payment_method": order.payment_method,
        "cancellable": order.status in CANCELLABLE_STATUSES,
        "next_status": NEXT_STATUS.get(order.status),
        "items": [
            {
                "dish_id": item.dish_id,
                "dish_name": item.dish_name,
                "unit_price": item.unit_price,
                "quantity": item.quantity,
                "line_total": item.unit_price * item.quantity,
            }
            for item in sorted(order.items, key=lambda i: i.id)
        ],
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
    }


def _load_user_order(db: Session, user: User, order_id: int) -> Order:
    order = db.execute(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .where(Order.id == order_id, Order.user_id == user.id)
    ).scalar_one_or_none()
    if order is None:
        raise CommerceError(
            status_code=404,
            code="ORDER_NOT_FOUND",
            message=f"Order '{order_id}' was not found",
        )
    return order


def preview_order(
    db: Session,
    user: User,
    *,
    now: datetime | None = None,
) -> dict:
    """Validate the cart, run guardrails, and issue a 10-minute confirmation ID."""
    cart = load_cart_with_items(db, user)
    if cart is None or not cart.items:
        raise CommerceError(
            status_code=400,
            code="EMPTY_CART",
            message="Your cart is empty",
        )

    restaurant: Restaurant | None = cart.restaurant
    if restaurant is None:
        raise CommerceError(
            status_code=400,
            code="EMPTY_CART",
            message="Cart has no associated restaurant",
        )

    is_open_now, closed_reason = is_restaurant_open(restaurant, now)
    if not is_open_now:
        raise CommerceError(
            status_code=409,
            code="RESTAURANT_CLOSED",
            message=closed_reason or "Restaurant is currently closed",
            details={"restaurant_id": restaurant.id, "open_hours": restaurant.open_hours},
        )

    _check_cart_guardrails(user, cart.items)

    snapshot = build_cart_snapshot(cart)
    total = snapshot["total"]
    high_value = requires_high_value_confirmation(total)

    current_utc = _to_utc(now)
    expires_at = current_utc + timedelta(minutes=CONFIRMATION_TTL_MINUTES)

    confirmation = Confirmation(
        user_id=user.id,
        cart_snapshot=snapshot,
        total=total,
        expires_at=expires_at,
        used=False,
    )
    db.add(confirmation)
    db.commit()
    db.refresh(confirmation)

    return {
        "confirmation_id": confirmation.id,
        "expires_at": confirmation.expires_at.isoformat(),
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "open_hours": restaurant.open_hours,
        },
        "items": snapshot["items"],
        "total": total,
        "payment_method": "COD",
        "high_value": high_value,
        "high_value_threshold": HIGH_VALUE_THRESHOLD,
        "requires_confirm_high_value": high_value,
    }


def place_order(
    db: Session,
    user: User,
    confirmation_id: str,
    confirm_high_value: bool = False,
    *,
    now: datetime | None = None,
) -> dict:
    """Atomically validate and consume a confirmation ID, then place a COD order."""
    current_utc = _to_utc(now)

    # Row-lock the confirmation inside this transaction so concurrent requests serialize.
    confirmation = db.execute(
        select(Confirmation)
        .where(Confirmation.id == confirmation_id.strip())
        .with_for_update()
    ).scalar_one_or_none()

    if confirmation is None:
        raise CommerceError(
            status_code=404,
            code="CONFIRMATION_NOT_FOUND",
            message="Confirmation ID was not found",
        )
    if confirmation.user_id != user.id:
        raise CommerceError(
            status_code=403,
            code="CONFIRMATION_WRONG_USER",
            message="Confirmation ID does not belong to this user",
        )
    if confirmation.used:
        raise CommerceError(
            status_code=409,
            code="CONFIRMATION_ALREADY_USED",
            message="Confirmation ID has already been used",
        )

    expires_at_utc = _to_utc(confirmation.expires_at)
    if expires_at_utc <= current_utc:
        raise CommerceError(
            status_code=409,
            code="CONFIRMATION_EXPIRED",
            message="Confirmation ID has expired; please preview your order again",
        )

    cart = load_cart_with_items(db, user)
    if cart is None or not cart.items or cart.restaurant is None:
        raise CommerceError(
            status_code=400,
            code="EMPTY_CART",
            message="Your cart is empty",
        )

    restaurant = cart.restaurant
    is_open_now, closed_reason = is_restaurant_open(restaurant, now)
    if not is_open_now:
        raise CommerceError(
            status_code=409,
            code="RESTAURANT_CLOSED",
            message=closed_reason or "Restaurant is currently closed",
            details={"restaurant_id": restaurant.id, "open_hours": restaurant.open_hours},
        )

    _check_cart_guardrails(user, cart.items)

    current_snapshot = build_cart_snapshot(cart)
    if (
        current_snapshot != confirmation.cart_snapshot
        or current_snapshot["total"] != confirmation.total
    ):
        raise CommerceError(
            status_code=409,
            code="CART_CHANGED",
            message="Your cart has changed since preview; please preview again",
        )

    total = current_snapshot["total"]
    if requires_high_value_confirmation(total) and not confirm_high_value:
        raise CommerceError(
            status_code=400,
            code="HIGH_VALUE_CONFIRMATION_REQUIRED",
            message=(
                f"Orders above Rs {HIGH_VALUE_THRESHOLD} require confirm_high_value=true"
            ),
            details={"total": total, "high_value_threshold": HIGH_VALUE_THRESHOLD},
        )

    # Atomic conditional update ensures the confirmation can be used strictly once.
    claimed = db.execute(
        update(Confirmation)
        .where(
            Confirmation.id == confirmation.id,
            Confirmation.user_id == user.id,
            Confirmation.used.is_(False),
            Confirmation.expires_at > current_utc,
        )
        .values(used=True)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise CommerceError(
            status_code=409,
            code="CONFIRMATION_ALREADY_USED",
            message="Confirmation ID has already been used or expired",
        )

    order = Order(
        user_id=user.id,
        restaurant_id=restaurant.id,
        confirmation_id=confirmation.id,
        status="PLACED",
        total=total,
        payment_method="COD",
    )
    db.add(order)
    db.flush()

    for item in current_snapshot["items"]:
        db.add(
            OrderItem(
                order_id=order.id,
                dish_id=item["dish_id"],
                dish_name=item["name"],
                unit_price=item["unit_price"],
                quantity=item["quantity"],
            )
        )

    db.execute(delete(CartItem).where(CartItem.cart_id == cart.id))
    cart.restaurant_id = None

    db.commit()
    loaded = _load_user_order(db, user, order.id)
    return _serialize_order(loaded)


def list_orders(db: Session, user: User) -> list[dict]:
    orders = db.execute(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .where(Order.user_id == user.id)
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).scalars().all()
    return [_serialize_order(o) for o in orders]


def get_order(db: Session, user: User, order_id: int) -> dict:
    order = _load_user_order(db, user, order_id)
    return _serialize_order(order)


def advance_order_status(db: Session, user: User, order_id: int) -> dict:
    """Simulator: advance PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED."""
    order = _load_user_order(db, user, order_id)
    next_status = NEXT_STATUS.get(order.status)
    if next_status is None:
        raise CommerceError(
            status_code=409,
            code="CANNOT_ADVANCE",
            message=f"Order in status '{order.status}' cannot be advanced further",
            details={"status": order.status},
        )
    order.status = next_status
    db.commit()
    return _serialize_order(_load_user_order(db, user, order.id))


def advance_all_active_orders(db: Session) -> int:
    """Advance every active order by exactly one step without reviving CANCELLED orders.

    Runs in reverse status order so an order never skips multiple steps in one tick.
    """
    updated = 0
    for current_status in ("OUT_FOR_DELIVERY", "PREPARING", "ACCEPTED", "PLACED"):
        next_status = NEXT_STATUS[current_status]
        result = db.execute(
            update(Order)
            .where(Order.status == current_status)
            .values(status=next_status)
        )
        updated += result.rowcount or 0
    db.commit()
    return updated


def cancel_order(db: Session, user: User, order_id: int) -> dict:
    """Cancel an order only before it reaches PREPARING (PLACED or ACCEPTED)."""
    order = _load_user_order(db, user, order_id)
    if order.status == "CANCELLED":
        raise CommerceError(
            status_code=409,
            code="ALREADY_CANCELLED",
            message="Order is already cancelled",
        )
    if order.status not in CANCELLABLE_STATUSES:
        raise CommerceError(
            status_code=409,
            code="CANNOT_CANCEL",
            message=(
                f"Order cannot be cancelled once it is '{order.status}'. "
                "Cancellation is allowed only before PREPARING."
            ),
            details={"status": order.status},
        )
    order.status = "CANCELLED"
    db.commit()
    return _serialize_order(_load_user_order(db, user, order.id))
