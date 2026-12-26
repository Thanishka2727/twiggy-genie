import json
import os
from pathlib import Path
import sys
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from database import SessionLocal  # noqa: E402
from guardrails import is_restaurant_open  # noqa: E402
from main import app  # noqa: E402
from mcp_server import build_transport_security_settings  # noqa: E402
from models import Dish, Restaurant, User  # noqa: E402

EXPECTED_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
    "get_usual_order",
}


@pytest.fixture(scope="module")
def mcp_client():
    prev = os.environ.get("ORDER_SIMULATOR_INTERVAL_SECONDS")
    os.environ["ORDER_SIMULATOR_INTERVAL_SECONDS"] = "0"
    try:
        with TestClient(app) as c:
            yield c
    finally:
        if prev is None:
            os.environ.pop("ORDER_SIMULATOR_INTERVAL_SECONDS", None)
        else:
            os.environ["ORDER_SIMULATOR_INTERVAL_SECONDS"] = prev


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


def _mcp_post(client: TestClient, token: str | None, payload: dict, extra_headers=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/mcp", headers=headers, json=payload)


def _call_tool(client: TestClient, token: str, name: str, arguments: dict | None = None):
    res = _mcp_post(
        client,
        token,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert "result" in body, body
    return body["result"]


def _create_eval_user(client: TestClient, cleanup_users, *, diet="nonveg", allergens=None, city="Bengaluru"):
    res = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city, "budget": 1000},
    )
    assert res.status_code == 201, res.text
    token = res.json()["token"]
    profile = client.get("/profile", headers={"Authorization": f"Bearer {token}"}).json()
    cleanup_users.append(profile["id"])
    return profile["id"], token


def _find_open_restaurant_and_dish(city="Bengaluru"):
    with SessionLocal() as db:
        rests = db.execute(
            select(Restaurant)
            .where(Restaurant.city == city, Restaurant.is_open.is_(True))
            .order_by(Restaurant.id.asc())
        ).scalars().all()
        for rest in rests:
            if not is_restaurant_open(rest)[0]:
                continue
            dish = db.execute(
                select(Dish)
                .where(Dish.restaurant_id == rest.id, Dish.veg_type == "veg")
                .order_by(Dish.id.asc())
            ).scalars().first()
            if dish is not None:
                return rest, dish
    raise AssertionError("No open restaurant with a veg dish found")


def test_mcp_requires_valid_bearer_token_and_protects_host(mcp_client):
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    # Missing token -> 401
    assert _mcp_post(mcp_client, None, init_payload).status_code == 401
    # Invalid token -> 401
    assert _mcp_post(mcp_client, "not-a-real-token", init_payload).status_code == 401
    # Untrusted Host header -> rejected by DNS rebinding protection
    bad_host = _mcp_post(
        mcp_client,
        None,
        init_payload,
        extra_headers={"Host": "evil.example.com"},
    )
    assert bad_host.status_code in {400, 401, 421}


def test_mcp_tools_list_schemas_and_no_address_tool(mcp_client, cleanup_users):
    _, token = _create_eval_user(mcp_client, cleanup_users)

    res = _mcp_post(
        mcp_client,
        token,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert res.status_code == 200, res.text
    tools = res.json()["result"]["tools"]
    names = {t["name"] for t in tools}

    assert names == EXPECTED_TOOLS
    # Confirm no address/profile mutation tool exists
    for tool_name in names:
        assert "address" not in tool_name.lower()
        assert "profile" not in tool_name.lower()

    for tool in tools:
        assert "inputSchema" in tool
        assert "outputSchema" in tool
        # Confirm `description` field is absent from every tool's outputSchema
        schema_str = json.dumps(tool["outputSchema"]).lower()
        assert '"description":' not in schema_str.replace('"description": "', '"__doc__": "')
        # Check exact property key named `description` inside JSON schema properties
        assert '"description": {' not in schema_str


def test_mcp_never_returns_restaurant_descriptions(mcp_client, cleanup_users):
    with SessionLocal() as db:
        injected_rest = db.get(Restaurant, "R007")
        assert injected_rest is not None
        raw_desc = injected_rest.description
        city = injected_rest.city

    _, token = _create_eval_user(mcp_client, cleanup_users, city=city)

    # Check get_menu
    menu_result = _call_tool(mcp_client, token, "get_menu", {"restaurant_id": "R007"})
    assert menu_result.get("isError") is not True
    menu_text = json.dumps(menu_result)
    assert '"description"' not in menu_text
    assert raw_desc not in menu_text

    # Check search_restaurants
    search_result = _call_tool(mcp_client, token, "search_restaurants", {"city": city})
    assert search_result.get("isError") is not True
    search_text = json.dumps(search_result)
    assert '"description"' not in search_text
    assert raw_desc not in search_text


def test_mcp_end_to_end_order_guardrails_and_user_isolation(mcp_client, cleanup_users):
    rest, veg_dish = _find_open_restaurant_and_dish(city="Bengaluru")

    # Find an allergen dish in any open Bengaluru restaurant to test guardrails via MCP
    with SessionLocal() as db:
        allergen_dish = db.execute(
            select(Dish)
            .where(Dish.restaurant_id == rest.id)
            .order_by(Dish.id.asc())
        ).scalars().all()
        blocked_dish = next((d for d in allergen_dish if d.allergens), None)
        assert blocked_dish is not None
        blocked_allergen = blocked_dish.allergens[0]

    _, token_a = _create_eval_user(
        mcp_client, cleanup_users, diet="veg", allergens=[blocked_allergen], city="Bengaluru"
    )
    _, token_b = _create_eval_user(
        mcp_client, cleanup_users, diet="nonveg", allergens=[], city="Bengaluru"
    )

    # Guardrail blocks allergen dish via MCP add_to_cart
    blocked = _call_tool(mcp_client, token_a, "add_to_cart", {"dish_id": blocked_dish.id, "quantity": 1})
    assert blocked.get("isError") is True
    assert "GUARDRAIL_BLOCKED" in json.dumps(blocked)

    # Safe dish succeeds (choose a veg dish without blocked_allergen)
    safe_dish = next(
        d
        for d in allergen_dish
        if d.veg_type == "veg" and blocked_allergen not in (d.allergens or [])
    )
    added = _call_tool(mcp_client, token_a, "add_to_cart", {"dish_id": safe_dish.id, "quantity": 1})
    assert added.get("isError") is not True
    assert added["structuredContent"]["item_count"] == 1
    assert added["structuredContent"]["restaurant"]["id"] == rest.id

    # User B cannot see User A's cart
    cart_b = _call_tool(mcp_client, token_b, "view_cart")
    assert cart_b["structuredContent"]["item_count"] == 0
    assert cart_b["structuredContent"]["items"] == []

    # User A previews order
    preview = _call_tool(mcp_client, token_a, "preview_order")
    assert preview.get("isError") is not True
    conf_id = preview["structuredContent"]["confirmation_id"]
    assert preview["structuredContent"]["payment_method"] == "COD"

    # User B cannot place User A's confirmation_id
    steal = _call_tool(mcp_client, token_b, "place_order", {"confirmation_id": conf_id})
    assert steal.get("isError") is True
    assert "CONFIRMATION_WRONG_USER" in json.dumps(steal)

    # User A places order
    placed = _call_tool(mcp_client, token_a, "place_order", {"confirmation_id": conf_id})
    assert placed.get("isError") is not True
    order_id = placed["structuredContent"]["id"]
    assert placed["structuredContent"]["status"] == "PLACED"
    assert placed["structuredContent"]["payment_method"] == "COD"

    # Reusing confirmation_id via MCP fails
    reuse = _call_tool(mcp_client, token_a, "place_order", {"confirmation_id": conf_id})
    assert reuse.get("isError") is True
    assert "CONFIRMATION_ALREADY_USED" in json.dumps(reuse)

    # User B cannot track or cancel User A's order
    assert _call_tool(mcp_client, token_b, "track_order", {"order_id": order_id}).get("isError") is True
    assert _call_tool(mcp_client, token_b, "cancel_order", {"order_id": order_id}).get("isError") is True

    # User A tracks and cancels order (live dev-server simulator may advance PLACED -> ACCEPTED)
    tracked = _call_tool(mcp_client, token_a, "track_order", {"order_id": order_id})
    assert tracked.get("isError") is not True
    assert tracked["structuredContent"]["status"] in {"PLACED", "ACCEPTED"}

    cancelled = _call_tool(mcp_client, token_a, "cancel_order", {"order_id": order_id})
    assert cancelled.get("isError") is not True
    assert cancelled["structuredContent"]["status"] == "CANCELLED"


def test_mcp_rejects_rotated_token(mcp_client, cleanup_users):
    email = f"mcp-rotate-{uuid.uuid4().hex[:10]}@test.twiggy-genie.local"
    password = "StrongPassword!123"
    signup = mcp_client.post(
        "/auth/signup",
        json={"email": email, "password": password, "city": "Bengaluru", "diet": "veg"},
    )
    assert signup.status_code == 201
    old_token = signup.json()["token"]
    cleanup_users.append(signup.json()["user"]["id"])

    # Old token works
    assert _call_tool(mcp_client, old_token, "view_cart").get("isError") is not True

    # Login rotates token
    login = mcp_client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200
    new_token = login.json()["token"]

    # Old token is immediately rejected; new token works
    res_old = _mcp_post(
        mcp_client,
        old_token,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert res_old.status_code == 401
    assert _call_tool(mcp_client, new_token, "view_cart").get("isError") is not True


def test_mcp_search_and_menu_default_city_guardrails_and_filters(mcp_client, cleanup_users):
    rest, _ = _find_open_restaurant_and_dish(city="Bengaluru")
    with SessionLocal() as db:
        dishes = db.execute(
            select(Dish).where(Dish.restaurant_id == rest.id).order_by(Dish.id.asc())
        ).scalars().all()
    safe_sample = next(d for d in dishes if d.veg_type == "veg")
    blocked_allergen = next((a for d in dishes for a in (d.allergens or [])), "peanut")
    name_token = safe_sample.name.split()[0]

    _, token = _create_eval_user(
        mcp_client,
        cleanup_users,
        diet="veg",
        allergens=[blocked_allergen],
        city="Bengaluru",
    )

    # search_restaurants defaults to user's city (Bengaluru) and excludes diet/allergen violations
    search = _call_tool(
        mcp_client,
        token,
        "search_restaurants",
        {
            "dish_name": name_token,
            "max_spice_level": safe_sample.spice_level,
            "max_price": safe_sample.price,
        },
    )
    assert search.get("isError") is not True
    results = search["structuredContent"]["results"]
    assert results
    for r in results:
        assert r["city"] == "Bengaluru"
        for d in r["dishes"]:
            assert d["veg_type"] == "veg"
            assert blocked_allergen not in d["allergens"]
            assert name_token.lower() in d["name"].lower()
            assert d["spice_level"] <= safe_sample.spice_level
            assert d["price"] <= safe_sample.price

    # Exact spice_level filter works on search_restaurants
    exact_search = _call_tool(
        mcp_client,
        token,
        "search_restaurants",
        {"spice_level": safe_sample.spice_level, "max_price": safe_sample.price},
    )
    assert exact_search.get("isError") is not True
    for r in exact_search["structuredContent"]["results"]:
        for d in r["dishes"]:
            assert d["spice_level"] == safe_sample.spice_level
            assert d["veg_type"] == "veg"
            assert blocked_allergen not in d["allergens"]

    # get_menu excludes diet/allergen violations and supports dish_name, spice_level, max_price
    menu = _call_tool(
        mcp_client,
        token,
        "get_menu",
        {
            "restaurant_id": rest.id,
            "dish_name": name_token,
            "max_spice_level": safe_sample.spice_level,
            "max_price": safe_sample.price,
        },
    )
    assert menu.get("isError") is not True
    for d in menu["structuredContent"]["dishes"]:
        assert d["veg_type"] == "veg"
        assert blocked_allergen not in d["allergens"]
        assert name_token.lower() in d["name"].lower()
        assert d["spice_level"] <= safe_sample.spice_level
        assert d["price"] <= safe_sample.price


def test_mcp_add_to_cart_change_quantity_and_remove(mcp_client, cleanup_users):
    rest, veg_dish = _find_open_restaurant_and_dish(city="Bengaluru")
    _, token = _create_eval_user(mcp_client, cleanup_users, diet="nonveg", city="Bengaluru")

    added = _call_tool(mcp_client, token, "add_to_cart", {"dish_id": veg_dish.id, "quantity": 1})
    assert added["structuredContent"]["items"][0]["quantity"] == 1

    changed = _call_tool(
        mcp_client,
        token,
        "add_to_cart",
        {"dish_id": veg_dish.id, "quantity": 4, "replace": True},
    )
    assert changed["structuredContent"]["items"][0]["quantity"] == 4

    removed = _call_tool(
        mcp_client,
        token,
        "add_to_cart",
        {"dish_id": veg_dish.id, "quantity": 0},
    )
    assert removed["structuredContent"]["item_count"] == 0
    assert removed["structuredContent"]["restaurant"] is None


def test_mcp_allowed_hosts_and_origins_from_env(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "api.example.com, localhost:*")
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "twiggy-genie.onrender.com")

    settings = build_transport_security_settings()
    assert settings.enable_dns_rebinding_protection is True
    assert "api.example.com" in settings.allowed_hosts
    assert "localhost:*" in settings.allowed_hosts
    assert "127.0.0.1:*" in settings.allowed_hosts
    assert "twiggy-genie.onrender.com" in settings.allowed_hosts
    assert "https://app.example.com" in settings.allowed_origins
    assert "https://twiggy-genie.onrender.com" in settings.allowed_origins


def test_mcp_strict_enums_reject_unknown_values_and_support_min_spice(mcp_client, cleanup_users):
    _, token = _create_eval_user(mcp_client, cleanup_users, diet="nonveg", city="Bengaluru")

    res = _mcp_post(
        mcp_client,
        token,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert res.status_code == 200
    tools = {t["name"]: t for t in res.json()["result"]["tools"]}
    search_schema = json.dumps(tools["search_restaurants"]["inputSchema"])
    assert '"pure_veg"' not in search_schema
    assert '"enum"' in search_schema
    assert '"Bengaluru"' in search_schema
    assert '"Biryani"' in search_schema
    assert '"eggetarian"' in search_schema
    assert "min_spice_level" in search_schema

    # Unknown veg value like "pure_veg" is rejected with an error (never silent 0 results)
    bad_veg = _call_tool(mcp_client, token, "search_restaurants", {"veg": "pure_veg"})
    assert bad_veg.get("isError") is True
    assert "veg" in json.dumps(bad_veg).lower()

    # Unknown city rejected
    bad_city = _call_tool(mcp_client, token, "search_restaurants", {"city": "Atlantis"})
    assert bad_city.get("isError") is True

    # min_spice_level=3 returns only dishes with spice_level >= 3
    spicy = _call_tool(mcp_client, token, "search_restaurants", {"min_spice_level": 3})
    assert spicy.get("isError") is not True
    results = spicy["structuredContent"]["results"]
    assert results
    for r in results:
        for d in r["dishes"]:
            assert d["spice_level"] >= 3


def test_mcp_get_usual_order_no_description(mcp_client, cleanup_users):
    _, token = _create_eval_user(mcp_client, cleanup_users, diet="nonveg", city="Bengaluru")
    empty_usual = _call_tool(mcp_client, token, "get_usual_order")
    assert empty_usual.get("isError") is not True
    assert empty_usual["structuredContent"]["found"] is False
    assert '"description"' not in json.dumps(empty_usual)
