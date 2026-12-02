"""Refresh the Central Asian populated-place catalog from GeoNames (CC BY 4.0)."""

import json
import os
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path


COUNTRIES = {
    "UZ": "Uzbekistan",
    "KZ": "Kazakhstan",
    "KG": "Kyrgyzstan",
    "TJ": "Tajikistan",
    "TM": "Turkmenistan",
}
COUNTRY_NAME_ALIASES = {
    "UZ": {"uzbekistan", "узбекистан", "ўзбекистон"},
    "KZ": {"kazakhstan", "казахстан", "қазақстан"},
    "KG": {"kyrgyzstan", "кыргызстан", "қырғызстан"},
    "TJ": {"tajikistan", "таджикистан", "тоҷикистон"},
    "TM": {"turkmenistan", "туркменистан", "türkmenistan", "түркменстан"},
}
COUNTRY_DATA_URL = "https://download.geonames.org/export/dump/{code}.zip"
OUTPUT = Path(__file__).resolve().parents[1] / "app" / "web" / "data" / "cities.json"
CITY_FEATURES = {"PPL", "PPLA", "PPLA2", "PPLA3", "PPLA4", "PPLC"}
MIN_CITY_POPULATION = 1000


def country_cities(code: str) -> list[dict[str, str]]:
    request = urllib.request.Request(
        COUNTRY_DATA_URL.format(code=code),
        headers={"User-Agent": "SmartAI-Assistant city-catalog updater"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        archive_bytes = response.read()

    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        with archive.open(f"{code}.txt") as source:
            places = {}
            for raw_line in source:
                fields = raw_line.decode("utf-8").rstrip("\n").split("\t")
                if (
                    len(fields) < 15
                    or fields[6] != "P"
                    or fields[7] not in CITY_FEATURES
                    or not fields[14].isdigit()
                    or fields[1].strip().casefold() in COUNTRY_NAME_ALIASES[code]
                ):
                    continue
                geoname_id, name = fields[0], fields[1].strip()
                population = int(fields[14])
                if population <= 0 or (fields[7] == "PPL" and population < MIN_CITY_POPULATION):
                    continue
                if geoname_id.isdigit() and name:
                    key = name.casefold()
                    if key not in places or population > places[key]["population"]:
                        places[key] = {
                            "id": geoname_id,
                            "name": name,
                            "population": population,
                        }

    return [
        {"id": city["id"], "name": city["name"]}
        for city in sorted(places.values(), key=lambda city: (city["name"].casefold(), city["id"]))
    ]


def main() -> None:
    countries = {code: country_cities(code) for code in COUNTRIES}
    if any(not cities for cities in countries.values()):
        raise RuntimeError("GeoNames returned an empty city list; the existing catalog was not changed.")

    payload = {
        "source": "GeoNames",
        "license": "CC BY 4.0",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "countries": countries,
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(dir=OUTPUT.parent, prefix="cities-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as destination:
            json.dump(payload, destination, ensure_ascii=False, indent=2)
            destination.write("\n")
        os.replace(temporary_path, OUTPUT)
    except Exception:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
        raise

    print(f"Updated {OUTPUT}")
    for code, cities in countries.items():
        print(f"{code}: {len(cities)} cities")


if __name__ == "__main__":
    main()
