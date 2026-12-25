import hashlib
import secrets

import bcrypt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from database import get_db
from models import Restaurant, User


def hash_password(password: str) -> str:
    """Hash a plain-text password with bcrypt."""
    password_bytes = password.encode("utf-8")
    if len(password_bytes) > 72:
        raise ValueError("Password must be 72 bytes or fewer for bcrypt")
    return bcrypt.hashpw(password_bytes, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Check a plain-text password against its stored bcrypt hash."""
    password_bytes = password.encode("utf-8")
    if not password_bytes or len(password_bytes) > 72:
        return False
    try:
        return bcrypt.checkpw(password_bytes, password_hash.encode("utf-8"))
    except ValueError:
        return False


def generate_token() -> str:
    """Generate a cryptographically random bearer token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a random API token with SHA-256 so only the hash is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def extract_bearer_token(authorization: str | None) -> str | None:
    """Extract the raw token from an 'Authorization: Bearer <token>' header."""
    if not authorization:
        return None
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def get_user_by_bearer_token(db: Session, authorization: str | None) -> User | None:
    """Reusable helper to find the user matching a Bearer token header.

    Both FastAPI endpoints and the future MCP server use this function.
    """
    token = extract_bearer_token(authorization)
    if not token:
        return None
    token_hash = hash_token(token)
    return db.execute(
        select(User).where(User.api_token_hash == token_hash)
    ).scalar_one_or_none()


def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    """FastAPI dependency that requires a valid Bearer token."""
    user = get_user_by_bearer_token(db, authorization)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_city_average_location(
    db: Session,
    city: str | None,
) -> tuple[float | None, float | None]:
    """Return the average (lat, lng) of restaurants in the given city."""
    if not city or not city.strip():
        return None, None
    row = db.execute(
        select(func.avg(Restaurant.lat), func.avg(Restaurant.lng)).where(
            func.lower(Restaurant.city) == city.strip().lower()
        )
    ).one()
    avg_lat, avg_lng = row
    if avg_lat is None or avg_lng is None:
        return None, None
    return round(float(avg_lat), 6), round(float(avg_lng), 6)


def resolve_location(
    db: Session,
    city: str | None,
    lat: float | None,
    lng: float | None,
) -> tuple[float | None, float | None]:
    """Keep provided lat/lng, or fill missing values from the city's restaurant average."""
    if lat is not None and lng is not None:
        return lat, lng
    avg_lat, avg_lng = get_city_average_location(db, city)
    return (
        avg_lat if lat is None else lat,
        avg_lng if lng is None else lng,
    )
