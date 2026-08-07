"""Map positions for the standard systems shown on the 국가규격 world map.

Each entry is the seat of the body that issues the standard system, so an
unconfigured system simply has no dot rather than a wrong one.
"""

STANDARD_SYSTEM_LOCATIONS = {
    "KS": {"name": "대한민국", "lat": 37.5665, "lon": 126.9780},
    "JIS": {"name": "일본", "lat": 35.6895, "lon": 139.6917},
    "EN": {"name": "유럽 CEN", "lat": 50.8503, "lon": 4.3517},
    "ISO": {"name": "국제 ISO", "lat": 46.2044, "lon": 6.1432},
    "ASTM": {"name": "미국 ASTM", "lat": 39.9526, "lon": -75.1652},
    "ASME": {"name": "미국 ASME", "lat": 40.7128, "lon": -74.0060},
    "SAE": {"name": "미국 SAE", "lat": 42.3314, "lon": -83.0458},
    "API": {"name": "미국 API", "lat": 38.9072, "lon": -77.0369},
    "DIN": {"name": "독일", "lat": 52.5200, "lon": 13.4050},
    "BS": {"name": "영국", "lat": 51.5074, "lon": -0.1278},
    "NF": {"name": "프랑스", "lat": 48.8566, "lon": 2.3522},
    "UNI": {"name": "이탈리아", "lat": 45.4642, "lon": 9.1900},
    "GB": {"name": "중국", "lat": 39.9042, "lon": 116.4074},
    "GOST": {"name": "러시아", "lat": 55.7558, "lon": 37.6173},
    "IS": {"name": "인도", "lat": 28.6139, "lon": 77.2090},
    "AS": {"name": "호주", "lat": -33.8688, "lon": 151.2093},
    "CSA": {"name": "캐나다", "lat": 43.6532, "lon": -79.3832},
    "ABNT": {"name": "브라질", "lat": -22.9068, "lon": -43.1729},
}

# Red marks a system with standards still awaiting review, green marks a clean one.
REVIEW_PENDING_COLOR = "#E5484D"
REVIEW_CLEAR_COLOR = "#2FA84F"


def locate(country: str) -> dict | None:
    """Return the map position for a standard system, or None when it is unmapped."""
    return STANDARD_SYSTEM_LOCATIONS.get(country.strip().upper())


def to_rgb(hex_color: str) -> list[int]:
    """Convert '#E5484D' to [229, 72, 77] for deck.gl fill colours."""
    value = hex_color.lstrip("#")
    return [int(value[index:index + 2], 16) for index in (0, 2, 4)]
