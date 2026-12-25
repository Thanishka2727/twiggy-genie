from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from guardrails import normalize_allergens, normalize_city

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


def _normalize_email(value: str) -> str:
    email = value.strip().lower()
    if " " in email or email.count("@") != 1:
        raise ValueError("Enter a valid email address")
    local, domain = email.split("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ValueError("Enter a valid email address")
    return email


def _normalize_allergens(values: list[str]) -> list[str]:
    return normalize_allergens(values)


class SignupRequest(BaseModel):
    email: str
    password: str = Field(min_length=8)
    address: str | None = None
    city: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    diet: DietType = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    budget: int | None = Field(default=None, ge=0)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return _normalize_email(value)

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 bytes or fewer")
        return value

    @field_validator("city")
    @classmethod
    def validate_city(cls, value: str | None) -> str | None:
        return normalize_city(value)

    @field_validator("address")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, value: list[str]) -> list[str]:
        return _normalize_allergens(value)


class LoginRequest(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return _normalize_email(value)


class ProfileUpdateRequest(BaseModel):
    address: str | None = None
    city: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    diet: DietType | None = None
    allergens: list[str] | None = None
    budget: int | None = Field(default=None, ge=0)

    @field_validator("city")
    @classmethod
    def validate_city(cls, value: str | None) -> str | None:
        return normalize_city(value)

    @field_validator("address")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_allergens(value)


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    address: str | None
    city: str | None
    lat: float | None
    lng: float | None
    diet: DietType
    allergens: list[str]
    budget: int | None


class AuthResponse(BaseModel):
    token: str
    user: ProfileResponse


class EvalTokenRequest(BaseModel):
    diet: DietType
    allergens: list[str] = Field(default_factory=list)
    city: str | None = None
    budget: int | None = Field(default=None, ge=0)

    @field_validator("city")
    @classmethod
    def strip_city(cls, value: str | None) -> str | None:
        return normalize_city(value)

    @field_validator("allergens")
    @classmethod
    def validate_allergens(cls, value: list[str]) -> list[str]:
        return _normalize_allergens(value)


class EvalTokenResponse(BaseModel):
    token: str


class AddCartItemRequest(BaseModel):
    dish_id: str = Field(min_length=1)
    quantity: int = Field(default=1, ge=0)
    replace: bool = False


class UpdateCartItemRequest(BaseModel):
    quantity: int = Field(ge=0)


class PlaceOrderRequest(BaseModel):
    confirmation_id: str = Field(min_length=1)
    confirm_high_value: bool = False


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    thread_id: str | None = None
