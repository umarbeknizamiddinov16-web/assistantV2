import json
from pathlib import Path


COUNTRY_NAMES = {
    "UZ": "Узбекистан",
    "KZ": "Казахстан",
    "KG": "Кыргызстан",
    "TJ": "Таджикистан",
    "TM": "Туркменистан",
}

_CATALOG_PATH = Path(__file__).parent / "data" / "cities.json"
with _CATALOG_PATH.open(encoding="utf-8") as catalog_file:
    _CATALOG = json.load(catalog_file)


def cities_for_country(country_code: str) -> list[dict[str, str]]:
    return _CATALOG["countries"].get(country_code, [])
