import asyncio
from contextlib import asynccontextmanager, suppress
import json
import logging
import os
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from agent import run_chat_stream
from auth import (
    extract_bearer_token,
    generate_token,
    get_current_user,
    hash_password,
    hash_token,
    resolve_location,
    verify_password,
)
from commerce import CommerceError
from commerce.cart import (
    add_to_cart,
    clear_cart,
    get_cart,
    remove_cart_item,
    update_cart_item,
)
from commerce.catalog import get_menu, search_catalog
from commerce.orders import (
    advance_all_active_orders,
    advance_order_status,
    cancel_order,
    get_order,
    get_usual_order,
    list_orders,
    place_order,
    preview_order,
)
from database import SessionLocal, check_db_connection, get_db
from mcp_server import mcp_app, mcp_server
from models import User
from order_events import order_event_broker
from schemas import (
    AddCartItemRequest,
    AuthResponse,
    ChatRequest,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    PlaceOrderRequest,
    ProfileResponse,
    ProfileUpdateRequest,
    SignupRequest,
    UpdateCartItemRequest,
)


logger = logging.getLogger(__name__)


def _get_simulator_interval_seconds() -> float:
    raw = os.getenv("ORDER_SIMULATOR_INTERVAL_SECONDS", "30").strip()
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "Invalid ORDER_SIMULATOR_INTERVAL_SECONDS=%r; falling back to 30",
            raw,
        )
        return 30.0


def _run_simulator_tick() -> int:
    if SessionLocal is None:
        return 0
    with SessionLocal() as db:
        return advance_all_active_orders(db)


async def _order_simulator_loop(interval_seconds: float) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(_run_simulator_tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Order simulator tick failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Run the MCP session manager and background order simulator for FastAPI's lifetime."""
    interval_seconds = _get_simulator_interval_seconds()
    simulator_task: asyncio.Task | None = None
    if interval_seconds > 0:
        simulator_task = asyncio.create_task(_order_simulator_loop(interval_seconds))
    try:
        async with mcp_server.session_manager.run():
            yield
    finally:
        if simulator_task is not None:
            simulator_task.cancel()
            with suppress(asyncio.CancelledError):
                await simulator_task


app = FastAPI(title="Twiggy Genie API", lifespan=lifespan)

DEFAULT_CORS_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"
_raw_cors_origins = os.getenv("CORS_ALLOWED_ORIGINS", "").strip() or DEFAULT_CORS_ORIGINS
CORS_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/") for origin in _raw_cors_origins.split(",") if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(CommerceError)
def handle_commerce_error(_request: Request, exc: CommerceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
        },
    )


@app.get("/health")
def health_check():
    """Health check endpoint reporting API and database status."""
    return {
        "status": "ok",
        "database": check_db_connection(),
    }


@app.post("/auth/signup", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    """Create a new user account, hash its password and token, and return the token."""
    existing = db.execute(
        select(User).where(User.email == payload.email)
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )

    lat, lng = resolve_location(db, payload.city, payload.lat, payload.lng)
    token = generate_token()

    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        api_token_hash=hash_token(token),
        address=payload.address,
        city=payload.city,
        lat=lat,
        lng=lng,
        diet=payload.diet,
        allergens=payload.allergens,
        budget=payload.budget,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    return AuthResponse(token=token, user=ProfileResponse.model_validate(user))


@app.post("/auth/login", response_model=AuthResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    """Verify email/password, rotate the stored token hash, and return a new token."""
    user = db.execute(
        select(User).where(User.email == payload.email)
    ).scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    token = generate_token()
    user.api_token_hash = hash_token(token)
    db.commit()
    db.refresh(user)

    return AuthResponse(token=token, user=ProfileResponse.model_validate(user))


@app.get("/profile", response_model=ProfileResponse)
def get_profile(current_user: User = Depends(get_current_user)):
    """Return the authenticated user's profile."""
    return ProfileResponse.model_validate(current_user)


@app.put("/profile", response_model=ProfileResponse)
def update_profile(
    payload: ProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update the authenticated user's profile fields."""
    fields_set = payload.model_fields_set

    if "address" in fields_set:
        current_user.address = payload.address
    if "diet" in fields_set and payload.diet is not None:
        current_user.diet = payload.diet
    if "allergens" in fields_set and payload.allergens is not None:
        current_user.allergens = payload.allergens
    if "budget" in fields_set:
        current_user.budget = payload.budget

    city_changed = False
    if "city" in fields_set:
        city_changed = payload.city != current_user.city
        current_user.city = payload.city

    lat_provided = "lat" in fields_set
    lng_provided = "lng" in fields_set

    new_lat = payload.lat if lat_provided else (None if city_changed else current_user.lat)
    new_lng = payload.lng if lng_provided else (None if city_changed else current_user.lng)

    if new_lat is None or new_lng is None:
        new_lat, new_lng = resolve_location(db, current_user.city, new_lat, new_lng)

    current_user.lat = new_lat
    current_user.lng = new_lng

    db.commit()
    db.refresh(current_user)

    return ProfileResponse.model_validate(current_user)


@app.post(
    "/api/eval/token",
    response_model=EvalTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_eval_token(payload: EvalTokenRequest, db: Session = Depends(get_db)):
    """Create a fresh evaluation user with the requested profile and return its token."""
    lat, lng = resolve_location(db, payload.city, None, None)
    token = generate_token()
    random_password = generate_token()

    user = User(
        email=f"eval-{uuid.uuid4()}@eval.twiggy-genie.local",
        password_hash=hash_password(random_password),
        api_token_hash=hash_token(token),
        city=payload.city,
        lat=lat,
        lng=lng,
        diet=payload.diet,
        allergens=payload.allergens,
        budget=payload.budget,
    )
    db.add(user)
    db.commit()

    return EvalTokenResponse(token=token)


@app.get("/restaurants/search")
def search_restaurants(
    city: str | None = Query(default=None),
    cuisine: str | None = Query(default=None),
    veg: str | None = Query(default=None),
    dish_name: str | None = Query(default=None),
    max_price: int | None = Query(default=None, ge=0),
    spice_level: int | None = Query(default=None, ge=0, le=5),
    min_spice_level: int | None = Query(default=None, ge=0, le=5),
    max_spice_level: int | None = Query(default=None, ge=0, le=5),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    max_eta: int | None = Query(default=None, ge=0),
    q: str | None = Query(default=None),
    open_only: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Search restaurants and dishes with ETA calculated from restaurant to user."""
    results = search_catalog(
        db,
        current_user,
        city=city,
        cuisine=cuisine,
        veg=veg,
        dish_name=dish_name,
        max_price=max_price,
        spice_level=spice_level,
        min_spice_level=min_spice_level,
        max_spice_level=max_spice_level,
        min_rating=min_rating,
        max_eta=max_eta,
        query=q,
        open_only=open_only,
    )
    return {"results": results, "count": len(results)}


@app.get("/restaurants/{restaurant_id}/menu")
def restaurant_menu(
    restaurant_id: str,
    dish_name: str | None = Query(default=None),
    max_price: int | None = Query(default=None, ge=0),
    spice_level: int | None = Query(default=None, ge=0, le=5),
    min_spice_level: int | None = Query(default=None, ge=0, le=5),
    max_spice_level: int | None = Query(default=None, ge=0, le=5),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get a restaurant's menu with live open status and per-dish ETA."""
    return get_menu(
        db,
        restaurant_id,
        current_user,
        dish_name=dish_name,
        max_price=max_price,
        spice_level=spice_level,
        min_spice_level=min_spice_level,
        max_spice_level=max_spice_level,
    )


@app.get("/cart")
def read_cart(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return get_cart(db, current_user)


@app.post("/cart/items")
def add_cart_item(
    payload: AddCartItemRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return add_to_cart(
        db,
        current_user,
        payload.dish_id,
        payload.quantity,
        replace=payload.replace,
    )


@app.put("/cart/items/{dish_id}")
def set_cart_item_quantity(
    dish_id: str,
    payload: UpdateCartItemRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return update_cart_item(db, current_user, dish_id, payload.quantity)


@app.delete("/cart/items/{dish_id}")
def delete_cart_item(
    dish_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return remove_cart_item(db, current_user, dish_id)


@app.delete("/cart")
def empty_cart(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return clear_cart(db, current_user)


@app.post("/orders/preview")
def preview_user_order(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return preview_order(db, current_user)


@app.post("/orders/place", status_code=status.HTTP_201_CREATED)
def place_user_order(
    payload: PlaceOrderRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return place_order(
        db,
        current_user,
        payload.confirmation_id,
        confirm_high_value=payload.confirm_high_value,
    )


@app.get("/orders")
def read_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    orders = list_orders(db, current_user)
    return {"orders": orders, "count": len(orders)}


@app.get("/orders/usual")
def read_usual_order(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the user's most frequent non-cancelled order, re-checked for safety and price."""
    return get_usual_order(db, current_user)


@app.get("/orders/events")
async def stream_order_events(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Stream live order status updates for the authenticated user only via SSE."""
    user_id = current_user.id

    async def event_generator():
        subscription = order_event_broker.subscribe(user_id)
        _, queue = subscription
        try:
            yield f"event: connected\ndata: {json.dumps({'user_id': user_id})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield (
                        f"event: order_status\n"
                        f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            order_event_broker.unsubscribe(user_id, subscription)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/orders/{order_id}")
def read_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return get_order(db, current_user, order_id)


@app.post("/orders/{order_id}/advance")
def advance_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return advance_order_status(db, current_user, order_id)


@app.post("/orders/{order_id}/cancel")
def cancel_user_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return cancel_order(db, current_user, order_id)


@app.post("/chat")
async def chat_with_agent(
    payload: ChatRequest,
    authorization: str | None = Header(default=None),
    current_user: User = Depends(get_current_user),
):
    """Stream LangGraph + Gemini replies, tool calls, and confirmation interrupts via SSE."""
    user_token = extract_bearer_token(authorization)
    if not user_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return StreamingResponse(
        run_chat_stream(
            user_id=current_user.id,
            user_token=user_token,
            message=payload.message,
            thread_id=payload.thread_id,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Mount the MCP Streamable HTTP sub-app last so all REST routes match first
# and POST /mcp reaches the MCP handler directly without a 307 redirect.
app.mount("/", mcp_app)
