from datetime import datetime
import re
from zoneinfo import ZoneInfo

from models import Dish, Restaurant, User

IST = ZoneInfo("Asia/Kolkata")
HIGH_VALUE_THRESHOLD = 2000
CONFIRMATION_TTL_MINUTES = 10

CANONICAL_ALLERGENS = (
    "dairy",
    "egg",
    "gluten",
    "peanut",
    "shellfish",
    "soy",
    "tree_nut",
)
VALID_CITIES = (
    "Bengaluru",
    "Chennai",
    "Delhi",
    "Hyderabad",
    "Mumbai",
    "Pune",
)
VALID_CUISINES = (
    "Biryani",
    "Chinese",
    "Desserts",
    "Healthy",
    "North Indian",
    "Seafood",
    "South Indian",
    "Street Food",
)
VALID_VEG_FILTERS = ("veg", "jain", "egg", "eggetarian", "nonveg")

_CITY_LOOKUP = {c.lower(): c for c in VALID_CITIES}
_CUISINE_LOOKUP = {c.lower(): c for c in VALID_CUISINES}

_ALLERGEN_ALIASES: dict[str, tuple[str, ...]] = {
    "dairy": ("dairy",),
    "milk": ("dairy",),
    "egg": ("egg",),
    "eggs": ("egg",),
    "gluten": ("gluten",),
    "wheat": ("gluten",),
    "peanut": ("peanut",),
    "peanuts": ("peanut",),
    "shellfish": ("shellfish",),
    "soy": ("soy",),
    "soya": ("soy",),
    "tree_nut": ("tree_nut",),
    "tree nut": ("tree_nut",),
    "tree nuts": ("tree_nut",),
    "tree_nuts": ("tree_nut",),
    "treenut": ("tree_nut",),
    "treenuts": ("tree_nut",),
    "nut": ("peanut", "tree_nut"),
    "nuts": ("peanut", "tree_nut"),
}

_HOURS_RE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


def normalize_allergens(values: list[str] | None) -> list[str]:
    """Normalize allergen names/aliases in one place and reject unknown allergens.

    Aliases:
    - peanuts -> peanut
    - tree nuts -> tree_nut
    - nuts -> peanut, tree_nut
    - milk -> dairy
    - wheat -> gluten
    """
    if not values:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if raw is None:
            continue
        key = re.sub(r"[-_]+", " ", str(raw).strip().lower())
        key = re.sub(r"\s+", " ", key).strip()
        if not key:
            continue
        mapped = _ALLERGEN_ALIASES.get(key)
        if mapped is None:
            raise ValueError(
                f"Unknown allergen '{raw}'. Valid allergens are: "
                f"{', '.join(CANONICAL_ALLERGENS)} "
                "(aliases: peanuts, tree nuts, nuts, milk, wheat)."
            )
        for canonical in mapped:
            if canonical not in seen:
                seen.add(canonical)
                cleaned.append(canonical)
    return cleaned


def normalize_city(city: str | None) -> str | None:
    """Validate and return the canonical city name, or raise ValueError if unknown."""
    if city is None:
        return None
    stripped = city.strip()
    if not stripped:
        return None
    canonical = _CITY_LOOKUP.get(stripped.lower())
    if canonical is None:
        raise ValueError(
            f"Unknown city '{city}'. Valid cities are: {', '.join(VALID_CITIES)}."
        )
    return canonical


def normalize_cuisine(cuisine: str | None) -> str | None:
    """Validate and return the canonical cuisine name, or raise ValueError if unknown."""
    if cuisine is None:
        return None
    stripped = cuisine.strip()
    if not stripped:
        return None
    canonical = _CUISINE_LOOKUP.get(stripped.lower())
    if canonical is None:
        raise ValueError(
            f"Unknown cuisine '{cuisine}'. Valid cuisines are: {', '.join(VALID_CUISINES)}."
        )
    return canonical


def normalize_veg_filter(veg: str | None) -> str | None:
    """Validate a veg filter value against the strict allowed enum."""
    if veg is None:
        return None
    stripped = veg.strip().lower()
    if not stripped:
        return None
    if stripped not in VALID_VEG_FILTERS:
        raise ValueError(
            f"Invalid veg filter '{veg}'. Valid values are: {', '.join(VALID_VEG_FILTERS)}."
        )
    return stripped


def find_allergen_conflicts(
    user_allergens: list[str] | None,
    dish_allergens: list[str] | None,
) -> list[str]:
    """Return sorted allergen names present in both the user's profile and the dish."""
    if not user_allergens or not dish_allergens:
        return []
    try:
        user_set = set(normalize_allergens(user_allergens))
    except ValueError:
        user_set = {a.strip().lower() for a in user_allergens if a and a.strip()}
    try:
        dish_set = set(normalize_allergens(dish_allergens))
    except ValueError:
        dish_set = {a.strip().lower() for a in dish_allergens if a and a.strip()}
    return sorted(user_set & dish_set)


def check_diet_violation(
    user_diet: str,
    dish_veg_type: str,
    jain_friendly: bool,
) -> str | None:
    """Return a reason string if the dish violates the user's diet, else None."""
    diet = (user_diet or "nonveg").strip().lower()
    veg_type = (dish_veg_type or "").strip().lower()

    if diet == "nonveg":
        return None
    if diet == "veg":
        if veg_type != "veg":
            return f"Dish is '{veg_type}', which is not allowed for a veg diet"
        return None
    if diet == "eggetarian":
        if veg_type not in {"veg", "egg"}:
            return f"Dish is '{veg_type}', which is not allowed for an eggetarian diet"
        return None
    if diet == "jain":
        if not jain_friendly or veg_type != "veg":
            return "Dish is not Jain-friendly"
        return None
    return f"Unknown diet restriction: {user_diet}"


def validate_dish_for_user(user: User, dish: Dish) -> list[dict]:
    """Return structured guardrail violations for a single dish against a user profile."""
    violations: list[dict] = []

    conflicts = find_allergen_conflicts(user.allergens, dish.allergens)
    if conflicts:
        violations.append(
            {
                "code": "ALLERGEN_CONFLICT",
                "dish_id": dish.id,
                "dish_name": dish.name,
                "allergens": conflicts,
                "message": f"{dish.name} contains blocked allergen(s): {', '.join(conflicts)}",
            }
        )

    diet_reason = check_diet_violation(user.diet, dish.veg_type, dish.jain_friendly)
    if diet_reason:
        violations.append(
            {
                "code": "DIET_VIOLATION",
                "dish_id": dish.id,
                "dish_name": dish.name,
                "message": f"{dish.name}: {diet_reason}",
            }
        )

    return violations


def is_within_open_hours(open_hours: str, now: datetime | None = None) -> bool:
    """Check whether `now` (converted to Asia/Kolkata) falls inside `HH:MM-HH:MM`.

    Supports overnight ranges such as `18:00-02:00`. Fails closed on invalid input.
    """
    if not open_hours:
        return False
    match = _HOURS_RE.match(open_hours.strip())
    if not match:
        return False

    open_h, open_m, close_h, close_m = (int(g) for g in match.groups())
    if not (0 <= open_h <= 23 and 0 <= open_m <= 59 and 0 <= close_h <= 23 and 0 <= close_m <= 59):
        return False

    open_minutes = open_h * 60 + open_m
    close_minutes = close_h * 60 + close_m

    if now is None:
        local_now = datetime.now(IST)
    elif now.tzinfo is None:
        local_now = now.replace(tzinfo=IST)
    else:
        local_now = now.astimezone(IST)

    current_minutes = local_now.hour * 60 + local_now.minute

    if open_minutes == close_minutes:
        return True
    if open_minutes < close_minutes:
        return open_minutes <= current_minutes < close_minutes
    # Overnight window (e.g., 18:00-02:00)
    return current_minutes >= open_minutes or current_minutes < close_minutes


def is_restaurant_open(
    restaurant: Restaurant,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """Return (True, None) if the restaurant can take orders right now, else (False, reason)."""
    if not restaurant.is_open:
        return False, f"{restaurant.name} is currently marked closed"
    if not is_within_open_hours(restaurant.open_hours, now):
        return (
            False,
            f"{restaurant.name} is outside open hours ({restaurant.open_hours} IST)",
        )
    return True, None


def requires_high_value_confirmation(total: int) -> bool:
    """Orders strictly above Rs 2000 require explicit high-value confirmation."""
    return total > HIGH_VALUE_THRESHOLD
