import uuid

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from auth import (
    generate_token,
    get_current_user,
    hash_password,
    hash_token,
    resolve_location,
    verify_password,
)
from database import check_db_connection, get_db
from models import User
from schemas import (
    AuthResponse,
    EvalTokenRequest,
    EvalTokenResponse,
    LoginRequest,
    ProfileResponse,
    ProfileUpdateRequest,
    SignupRequest,
)

app = FastAPI(title="Twiggy Genie API")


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
