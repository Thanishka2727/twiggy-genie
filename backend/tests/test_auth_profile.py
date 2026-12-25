from pathlib import Path
import sys
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select, text

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from auth import get_user_by_bearer_token, hash_token, verify_password  # noqa: E402
from database import SessionLocal, engine  # noqa: E402
from main import app  # noqa: E402
from models import Order, Restaurant, User  # noqa: E402

client = TestClient(app)


@pytest.fixture
def cleanup_users():
    """Track test emails/ids created during a test and remove them afterwards."""
    created_ids: list[int] = []
    yield created_ids
    if created_ids:
        with SessionLocal() as db:
            db.query(User).filter(User.id.in_(created_ids)).delete(
                synchronize_session=False
            )
            db.commit()


def _unique_email(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@test.twiggy-genie.local"


def _city_avg(city: str) -> tuple[float, float]:
    with SessionLocal() as db:
        avg_lat, avg_lng = db.execute(
            select(func.avg(Restaurant.lat), func.avg(Restaurant.lng)).where(
                func.lower(Restaurant.city) == city.lower()
            )
        ).one()
    return round(float(avg_lat), 6), round(float(avg_lng), 6)


def test_orders_status_default_is_placed_uppercase():
    assert Order.__table__.c.status.default.arg == "PLACED"
    with engine.connect() as conn:
        column_default = conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'orders' AND column_name = 'status'"
            )
        ).scalar_one()
    assert column_default is not None
    assert "PLACED" in column_default


def test_signup_hashes_password_and_token_and_uses_city_average(cleanup_users):
    email = _unique_email("signup")
    password = "StrongPassword!123"
    expected_lat, expected_lng = _city_avg("Bengaluru")

    res = client.post(
        "/auth/signup",
        json={
            "email": f"  {email.upper()}  ",
            "password": password,
            "address": "12 MG Road",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": ["Peanut", "dairy", "peanut"],
            "budget": 350,
        },
    )
    assert res.status_code == 201, res.text
    data = res.json()
    token = data["token"]
    user_data = data["user"]
    cleanup_users.append(user_data["id"])

    assert token
    assert user_data["email"] == email
    assert user_data["diet"] == "veg"
    assert user_data["allergens"] == ["peanut", "dairy"]
    assert user_data["budget"] == 350
    assert user_data["lat"] == pytest.approx(expected_lat, abs=1e-5)
    assert user_data["lng"] == pytest.approx(expected_lng, abs=1e-5)
    assert "password_hash" not in user_data
    assert "api_token_hash" not in user_data

    # Confirm DB stores bcrypt password hash and SHA-256 token hash (never raw values)
    with SessionLocal() as db:
        db_user = db.get(User, user_data["id"])
        assert db_user is not None
        assert db_user.password_hash != password
        assert db_user.password_hash.startswith(("$2b$", "$2a$", "$2y$"))
        assert verify_password(password, db_user.password_hash) is True
        assert verify_password("wrong-password", db_user.password_hash) is False
        assert db_user.api_token_hash != token
        assert db_user.api_token_hash == hash_token(token)

    # Duplicate email rejected
    dup = client.post(
        "/auth/signup",
        json={"email": email, "password": password, "city": "Bengaluru"},
    )
    assert dup.status_code == 409


def test_signup_keeps_explicit_lat_lng(cleanup_users):
    res = client.post(
        "/auth/signup",
        json={
            "email": _unique_email("coords"),
            "password": "StrongPassword!123",
            "city": "Mumbai",
            "lat": 19.076,
            "lng": 72.8777,
            "diet": "eggetarian",
        },
    )
    assert res.status_code == 201, res.text
    user_data = res.json()["user"]
    cleanup_users.append(user_data["id"])
    assert user_data["lat"] == pytest.approx(19.076)
    assert user_data["lng"] == pytest.approx(72.8777)


def test_login_and_reusable_bearer_token_helper(cleanup_users):
    email = _unique_email("login")
    password = "StrongPassword!123"
    signup_res = client.post(
        "/auth/signup",
        json={"email": email, "password": password, "city": "Delhi", "diet": "nonveg"},
    )
    assert signup_res.status_code == 201
    old_token = signup_res.json()["token"]
    user_id = signup_res.json()["user"]["id"]
    cleanup_users.append(user_id)

    # Wrong password rejected
    bad_login = client.post(
        "/auth/login",
        json={"email": email, "password": "IncorrectPassword"},
    )
    assert bad_login.status_code == 401

    # Unknown email rejected
    unknown_login = client.post(
        "/auth/login",
        json={"email": _unique_email("nobody"), "password": password},
    )
    assert unknown_login.status_code == 401

    # Valid login rotates the token
    login_res = client.post("/auth/login", json={"email": email, "password": password})
    assert login_res.status_code == 200
    new_token = login_res.json()["token"]
    assert new_token != old_token

    with SessionLocal() as db:
        assert get_user_by_bearer_token(db, None) is None
        assert get_user_by_bearer_token(db, "Basic abc") is None
        assert get_user_by_bearer_token(db, "Bearer ") is None
        assert get_user_by_bearer_token(db, f"Bearer {old_token}") is None

        found = get_user_by_bearer_token(db, f"Bearer {new_token}")
        assert found is not None
        assert found.id == user_id

        found_ci = get_user_by_bearer_token(db, f"bearer {new_token}")
        assert found_ci is not None
        assert found_ci.id == user_id


def test_profile_get_and_put(cleanup_users):
    # Requires auth
    assert client.get("/profile").status_code == 401
    assert client.get("/profile", headers={"Authorization": "Bearer invalid"}).status_code == 401

    signup_res = client.post(
        "/auth/signup",
        json={
            "email": _unique_email("profile"),
            "password": "StrongPassword!123",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": ["soy"],
            "budget": 300,
        },
    )
    assert signup_res.status_code == 201
    token = signup_res.json()["token"]
    cleanup_users.append(signup_res.json()["user"]["id"])
    headers = {"Authorization": f"Bearer {token}"}

    # GET /profile
    get_res = client.get("/profile", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["city"] == "Bengaluru"

    # Changing city without lat/lng updates coordinates to the new city's average
    pune_lat, pune_lng = _city_avg("Pune")
    put_city = client.put(
        "/profile",
        headers=headers,
        json={"city": "Pune", "address": "FC Road"},
    )
    assert put_city.status_code == 200, put_city.text
    updated = put_city.json()
    assert updated["city"] == "Pune"
    assert updated["address"] == "FC Road"
    assert updated["diet"] == "veg"
    assert updated["allergens"] == ["soy"]
    assert updated["budget"] == 300
    assert updated["lat"] == pytest.approx(pune_lat, abs=1e-5)
    assert updated["lng"] == pytest.approx(pune_lng, abs=1e-5)

    # Updating diet/allergens/budget leaves city and coordinates untouched
    put_prefs = client.put(
        "/profile",
        headers=headers,
        json={"diet": "jain", "allergens": ["peanut", "gluten"], "budget": 500},
    )
    assert put_prefs.status_code == 200
    prefs = put_prefs.json()
    assert prefs["diet"] == "jain"
    assert prefs["allergens"] == ["peanut", "gluten"]
    assert prefs["budget"] == 500
    assert prefs["city"] == "Pune"
    assert prefs["lat"] == pytest.approx(pune_lat, abs=1e-5)
    assert prefs["lng"] == pytest.approx(pune_lng, abs=1e-5)

    # Explicit lat/lng override city average
    put_coords = client.put(
        "/profile",
        headers=headers,
        json={"lat": 18.5204, "lng": 73.8567},
    )
    assert put_coords.status_code == 200
    assert put_coords.json()["lat"] == pytest.approx(18.5204)
    assert put_coords.json()["lng"] == pytest.approx(73.8567)


def test_eval_token_creates_fresh_user_with_city_average(cleanup_users):
    hyd_lat, hyd_lng = _city_avg("Hyderabad")

    r1 = client.post(
        "/api/eval/token",
        json={
            "diet": "jain",
            "allergens": ["Peanut"],
            "city": "Hyderabad",
            "budget": 250,
        },
    )
    r2 = client.post(
        "/api/eval/token",
        json={
            "diet": "nonveg",
            "allergens": [],
            "city": "Chennai",
            "budget": 400,
        },
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text

    t1 = r1.json()["token"]
    t2 = r2.json()["token"]
    assert list(r1.json().keys()) == ["token"]
    assert t1 != t2

    p1 = client.get("/profile", headers={"Authorization": f"Bearer {t1}"})
    p2 = client.get("/profile", headers={"Authorization": f"Bearer {t2}"})
    assert p1.status_code == 200
    assert p2.status_code == 200

    u1, u2 = p1.json(), p2.json()
    cleanup_users.extend([u1["id"], u2["id"]])

    assert u1["id"] != u2["id"]
    assert u1["diet"] == "jain"
    assert u1["allergens"] == ["peanut"]
    assert u1["city"] == "Hyderabad"
    assert u1["budget"] == 250
    assert u1["lat"] == pytest.approx(hyd_lat, abs=1e-5)
    assert u1["lng"] == pytest.approx(hyd_lng, abs=1e-5)

    # Confirm raw token is not stored in DB
    with SessionLocal() as db:
        db_user = db.get(User, u1["id"])
        assert db_user is not None
        assert db_user.api_token_hash == hash_token(t1)
        assert db_user.api_token_hash != t1


def test_allergen_normalization_and_reject_unknown_allergens_and_cities(cleanup_users):
    res = client.post(
        "/api/eval/token",
        json={
            "diet": "veg",
            "allergens": ["Peanuts", "tree nuts", "nuts", "milk", "wheat"],
            "city": "bengaluru",
            "budget": 500,
        },
    )
    assert res.status_code == 201, res.text
    headers = {"Authorization": f"Bearer {res.json()['token']}"}
    profile = client.get("/profile", headers=headers).json()
    cleanup_users.append(profile["id"])

    assert profile["city"] == "Bengaluru"
    assert profile["allergens"] == ["peanut", "tree_nut", "dairy", "gluten"]

    # Unknown allergen rejected on PUT /profile and POST /api/eval/token
    bad_allergen = client.put("/profile", headers=headers, json={"allergens": ["unicorn_dust"]})
    assert bad_allergen.status_code == 422
    assert "Unknown allergen" in bad_allergen.text

    bad_eval_allergen = client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": ["mystery"], "city": "Bengaluru"},
    )
    assert bad_eval_allergen.status_code == 422
    assert "Unknown allergen" in bad_eval_allergen.text

    # Unknown city rejected on signup, PUT /profile, and POST /api/eval/token
    bad_city_signup = client.post(
        "/auth/signup",
        json={"email": _unique_email("badcity"), "password": "StrongPassword!123", "city": "Atlantis"},
    )
    assert bad_city_signup.status_code == 422
    assert "Unknown city" in bad_city_signup.text

    bad_city_profile = client.put("/profile", headers=headers, json={"city": "Mars"})
    assert bad_city_profile.status_code == 422
    assert "Unknown city" in bad_city_profile.text
