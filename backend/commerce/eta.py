import math

DEFAULT_TRAVEL_MINUTES = 15
HANDOVER_MINUTES = 5
MINUTES_PER_KM = 3.0  # ~20 km/h city delivery speed


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers between two coordinates."""
    earth_radius_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_km * c


def estimate_travel_minutes(
    rest_lat: float,
    rest_lng: float,
    user_lat: float | None,
    user_lng: float | None,
) -> int:
    """Estimate travel time in minutes from restaurant to user location."""
    if user_lat is None or user_lng is None:
        return DEFAULT_TRAVEL_MINUTES
    distance_km = haversine_km(rest_lat, rest_lng, user_lat, user_lng)
    return max(HANDOVER_MINUTES, round(HANDOVER_MINUTES + distance_km * MINUTES_PER_KM))


def estimate_eta_minutes(
    prep_minutes: int,
    rest_lat: float,
    rest_lng: float,
    user_lat: float | None,
    user_lng: float | None,
) -> int:
    """ETA = prep minutes + travel time from restaurant to user."""
    return int(prep_minutes) + estimate_travel_minutes(
        rest_lat, rest_lng, user_lat, user_lng
    )
