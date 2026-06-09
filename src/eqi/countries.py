from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Country:
    code: str
    name: str


COUNTRY_NAME_BY_CODE = {
    "AE": "United Arab Emirates",
    "AR": "Argentina",
    "AT": "Austria",
    "AU": "Australia",
    "BB": "Barbados",
    "BE": "Belgium",
    "BM": "Bermuda",
    "BR": "Brazil",
    "BS": "Bahamas",
    "CA": "Canada",
    "CH": "Switzerland",
    "CL": "Chile",
    "CN": "China",
    "CO": "Colombia",
    "CY": "Cyprus",
    "DE": "Germany",
    "DK": "Denmark",
    "ES": "Spain",
    "FI": "Finland",
    "FR": "France",
    "GB": "United Kingdom",
    "GG": "Guernsey",
    "HK": "Hong Kong",
    "IE": "Ireland",
    "IL": "Israel",
    "IN": "India",
    "IT": "Italy",
    "JP": "Japan",
    "KR": "South Korea",
    "KY": "Cayman Islands",
    "LU": "Luxembourg",
    "MH": "Marshall Islands",
    "MX": "Mexico",
    "NL": "Netherlands",
    "NO": "Norway",
    "NZ": "New Zealand",
    "PA": "Panama",
    "PE": "Peru",
    "PR": "Puerto Rico",
    "RU": "Russia",
    "SE": "Sweden",
    "SG": "Singapore",
    "TD": "Chad",
    "TW": "Taiwan",
    "US": "United States",
    "UY": "Uruguay",
    "VG": "British Virgin Islands",
    "ZA": "South Africa",
}

COUNTRY_CODE_ALIASES = {
    "america": "US",
    "britain": "GB",
    "cayman island": "KY",
    "cayman islands": "KY",
    "hong kong": "HK",
    "hong kong sar": "HK",
    "korea": "KR",
    "korea republic of": "KR",
    "republic of korea": "KR",
    "russian federation": "RU",
    "south korea": "KR",
    "taiwan": "TW",
    "taiwan province of china": "TW",
    "u k": "GB",
    "uk": "GB",
    "united kingdom": "GB",
    "u s": "US",
    "u s a": "US",
    "us": "US",
    "usa": "US",
    "united states": "US",
    "united states of america": "US",
    "virgin islands british": "VG",
}

for _code, _name in COUNTRY_NAME_BY_CODE.items():
    COUNTRY_CODE_ALIASES.setdefault(_name.lower(), _code)


def _country_key(value: str) -> str:
    return " ".join(
        value.strip()
        .lower()
        .replace(".", " ")
        .replace(",", " ")
        .replace("-", " ")
        .replace("_", " ")
        .split()
    )


def normalize_country(value: str | None) -> Country | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    upper = raw.upper()
    if upper in COUNTRY_NAME_BY_CODE:
        return Country(code=upper, name=COUNTRY_NAME_BY_CODE[upper])
    code = COUNTRY_CODE_ALIASES.get(_country_key(raw))
    if not code:
        return None
    return Country(code=code, name=COUNTRY_NAME_BY_CODE[code])
