from collections import Counter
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
from models import CartItem, Confirmation, Dish, Order, OrderItem, Restaurant, User
from order_events import build_order_status_event, order_event_broker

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
    previous_status = order.status
    restaurant_name = order.restaurant.name if order.restaurant else None
    order.status = next_status
    db.commit()
    order_event_broker.publish(
        user.id,
        build_order_status_event(
            order_id=order.id,
            restaurant_id=order.restaurant_id,
            restaurant_name=restaurant_name,
            previous_status=previous_status,
            status=next_status,
        ),
    )
    return _serialize_order(_load_user_order(db, user, order.id))


def advance_all_active_orders(db: Session) -> int:
    """Advance every active order by exactly one step without reviving CANCELLED orders.

    Runs in reverse status order so an order never skips multiple steps in one tick.
    Publishes per-user SSE events after committing.
    """
    transitions: list[tuple[int, int, str, str, str]] = []
    for current_status in ("OUT_FOR_DELIVERY", "PREPARING", "ACCEPTED", "PLACED"):
        next_status = NEXT_STATUS[current_status]
        rows = db.execute(
            update(Order)
            .where(Order.status == current_status)
            .values(status=next_status)
            .returning(Order.id, Order.user_id, Order.restaurant_id, Order.status)
        ).all()
        for order_id, user_id, restaurant_id, new_status in rows:
            transitions.append((order_id, user_id, restaurant_id, current_status, new_status))

    restaurant_names: dict[str, str] = {}
    if transitions:
        rest_ids = {t[2] for t in transitions}
        rest_rows = db.execute(
            select(Restaurant.id, Restaurant.name).where(Restaurant.id.in_(rest_ids))
        ).all()
        restaurant_names = {r_id: r_name for r_id, r_name in rest_rows}

    db.commit()

    for order_id, user_id, restaurant_id, prev_status, new_status in transitions:
        order_event_broker.publish(
            user_id,
            build_order_status_event(
                order_id=order_id,
                restaurant_id=restaurant_id,
                restaurant_name=restaurant_names.get(restaurant_id),
                previous_status=prev_status,
                status=new_status,
            ),
        )

    return len(transitions)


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
    previous_status = order.status
    restaurant_name = order.restaurant.name if order.restaurant else None
    order.status = "CANCELLED"
    db.commit()
    order_event_broker.publish(
        user.id,
        build_order_status_event(
            order_id=order.id,
            restaurant_id=order.restaurant_id,
            restaurant_name=restaurant_name,
            previous_status=previous_status,
            status="CANCELLED",
        ),
    )
    return _serialize_order(_load_user_order(db, user, order.id))


def get_usual_order(
    db: Session,
    user: User,
    *,
    now: datetime | None = None,
) -> dict:
    """Find the user's most frequent past non-cancelled order and re-check live safety & price.

    Re-checks current restaurant open status, current dish prices, and the user's
    current diet and allergen guardrails. Never returns raw restaurant descriptions.
    """
    orders = db.execute(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .where(Order.user_id == user.id, Order.status != "CANCELLED")
        .order_by(Order.created_at.desc(), Order.id.desc())
    ).scalars().all()

    counts: Counter = Counter()
    latest_by_sig: dict[tuple, Order] = {}
    for order in orders:
        if not order.items:
            continue
        sig = (
            order.restaurant_id,
            tuple(sorted((item.dish_id, item.quantity) for item in order.items)),
        )
        counts[sig] += 1
        # Orders are already sorted newest-first, so the first seen is the latest.
        if sig not in latest_by_sig:
            latest_by_sig[sig] = order

    if not counts:
        return {
            "found": False,
            "count": 0,
            "orderable": False,
            "restaurant": None,
            "items": [],
            "previous_total": 0,
            "current_total": 0,
            "price_changed": False,
            "high_value": False,
            "blocked_reasons": [],
        }

    # Tie-break by most recent order id (since latest_by_sig preserves newest-first order).
    best_sig = max(
        counts.keys(),
        key=lambda sig: (counts[sig], latest_by_sig[sig].id),
    )
    best_order = latest_by_sig[best_sig]
    frequency = counts[best_sig]

    restaurant = db.get(Restaurant, best_order.restaurant_id)
    blocked_reasons: list[str] = []
    if restaurant is None:
        return {
            "found": True,
            "count": frequency,
            "orderable": False,
            "restaurant": {
                "id": best_order.restaurant_id,
                "name": best_order.restaurant_id,
                "city": None,
                "cuisine": None,
                "open_hours": None,
                "is_open_now": False,
                "closed_reason": "Restaurant is no longer available",
            },
            "items": [],
            "previous_total": best_order.total,
            "current_total": 0,
            "price_changed": False,
            "high_value": False,
            "blocked_reasons": ["Restaurant is no longer available"],
        }

    is_open_now, closed_reason = is_restaurant_open(restaurant, now)
    if not is_open_now and closed_reason:
        blocked_reasons.append(closed_reason)

    dish_ids = [item.dish_id for item in best_order.items]
    dishes_map = {
        d.id: d
        for d in db.execute(select(Dish).where(Dish.id.in_(dish_ids))).scalars().all()
    }

    checked_items: list[dict] = []
    current_total = 0
    any_price_changed = False
    all_safe = True

    for order_item in sorted(best_order.items, key=lambda i: i.dish_id):
        dish = dishes_map.get(order_item.dish_id)
        if dish is None:
            all_safe = False
            reason = f"{order_item.dish_name} is no longer on the menu"
            blocked_reasons.append(reason)
            checked_items.append(
                {
                    "dish_id": order_item.dish_id,
                    "name": order_item.dish_name,
                    "quantity": order_item.quantity,
                    "previous_unit_price": order_item.unit_price,
                    "current_unit_price": None,
                    "price_changed": False,
                    "current_line_total": 0,
                    "available": False,
                    "safe": False,
                    "violations": [reason],
                }
            )
            continue

        violations = validate_dish_for_user(user, dish)
        violation_messages = [v["message"] for v in violations]
        if violation_messages:
            all_safe = False
            blocked_reasons.extend(violation_messages)

        price_changed = dish.price != order_item.unit_price
        if price_changed:
            any_price_changed = True
        line_total = dish.price * order_item.quantity
        current_total += line_total

        checked_items.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": order_item.quantity,
                "previous_unit_price": order_item.unit_price,
                "current_unit_price": dish.price,
                "price_changed": price_changed,
                "current_line_total": line_total,
                "available": True,
                "safe": len(violation_messages) == 0,
                "violations": violation_messages,
            }
        )

    return {
        "found": True,
        "count": frequency,
        "orderable": bool(is_open_now and all_safe and len(checked_items) > 0),
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "open_hours": restaurant.open_hours,
            "is_open_now": is_open_now,
            "closed_reason": closed_reason,
        },
        "items": checked_items,
        "previous_total": best_order.total,
        "current_total": current_total,
        "price_changed": any_price_changed,
        "high_value": requires_high_value_confirmation(current_total),
        "blocked_reasons": blocked_reasons,
    }
