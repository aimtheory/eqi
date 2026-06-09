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

US_STATE_NAME_BY_CODE = {
    "AL": "Alabama",
    "AK": "Alaska",
    "AZ": "Arizona",
    "AR": "Arkansas",
    "CA": "California",
    "CO": "Colorado",
    "CT": "Connecticut",
    "DE": "Delaware",
    "DC": "District of Columbia",
    "FL": "Florida",
    "GA": "Georgia",
    "HI": "Hawaii",
    "ID": "Idaho",
    "IL": "Illinois",
    "IN": "Indiana",
    "IA": "Iowa",
    "KS": "Kansas",
    "KY": "Kentucky",
    "LA": "Louisiana",
    "ME": "Maine",
    "MD": "Maryland",
    "MA": "Massachusetts",
    "MI": "Michigan",
    "MN": "Minnesota",
    "MS": "Mississippi",
    "MO": "Missouri",
    "MT": "Montana",
    "NE": "Nebraska",
    "NV": "Nevada",
    "NH": "New Hampshire",
    "NJ": "New Jersey",
    "NM": "New Mexico",
    "NY": "New York",
    "NC": "North Carolina",
    "ND": "North Dakota",
    "OH": "Ohio",
    "OK": "Oklahoma",
    "OR": "Oregon",
    "PA": "Pennsylvania",
    "RI": "Rhode Island",
    "SC": "South Carolina",
    "SD": "South Dakota",
    "TN": "Tennessee",
    "TX": "Texas",
    "UT": "Utah",
    "VT": "Vermont",
    "VA": "Virginia",
    "WA": "Washington",
    "WV": "West Virginia",
    "WI": "Wisconsin",
    "WY": "Wyoming",
}
US_STATE_NAME_ALIASES = {
    name.lower(): code for code, name in US_STATE_NAME_BY_CODE.items()
}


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


def normalize_sec_hq_country(value: str | None) -> Country | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if (
        raw.upper() in US_STATE_NAME_BY_CODE
        or _country_key(raw) in US_STATE_NAME_ALIASES
    ):
        return Country(code="US", name=COUNTRY_NAME_BY_CODE["US"])
    return normalize_country(raw)
