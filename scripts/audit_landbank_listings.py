#!/usr/bin/env python3
"""Nightly scrape of the published Louisville Landbank Authority portal inventory."""
import datetime
import json
import re
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://public-lky.epropertyplus.com"
API = BASE + "/landmgmtpub/remote/public/property/"
PAGE_SIZE = 250
LOJIC_ADDRESSES = "https://gis.lojic.org/maps/rest/services/LojicSolutions/OpenDataAddresses/MapServer/0/query"


def get_json(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "FWRD-Metro-Resident-Guide/4.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.loads(response.read().decode("utf-8"))


def published_inventory():
    rows = []
    expected_total = None
    for offset in range(0, 100000, PAGE_SIZE):
        page = get_json(
            API + "getPublishedProperties",
            {
                "limit": PAGE_SIZE,
                "page": offset // PAGE_SIZE + 1,
                "iDisplayStart": offset,
                "iDisplayLength": PAGE_SIZE,
                "json": json.dumps({"criterias": []}),
            },
        )
        if page.get("success") is not True:
            raise RuntimeError("LBA published inventory request failed")
        if expected_total is None:
            expected_total = int(page.get("size") or 0)
            if expected_total <= 0:
                raise RuntimeError("LBA portal returned an empty published inventory")
        elif int(page.get("size") or 0) != expected_total:
            raise RuntimeError("LBA inventory total changed during pagination")
        batch = page.get("rows") or []
        rows.extend(batch)
        if len(rows) >= expected_total:
            break
        if not batch:
            raise RuntimeError("LBA inventory pagination ended early")
    parcels = [str(row.get("parcelNumber") or "").strip() for row in rows]
    if len(rows) != expected_total or not all(parcels) or len(set(parcels)) != len(parcels):
        raise RuntimeError("Incomplete or duplicate LBA portal inventory; preserving previous snapshot")
    return rows


def address_points_by_parcel(parcel_ids):
    """Resolve missing portal coordinates from LOJIC by exact parcel ID."""
    parcel_ids = sorted({
        re.sub(r"[^A-Z0-9]", "", str(parcel or "").upper())
        for parcel in parcel_ids
    })
    coordinates = {}
    for start in range(0, len(parcel_ids), 100):
        batch = parcel_ids[start:start + 100]
        where = "PARCELID IN (" + ",".join("'" + parcel + "'" for parcel in batch) + ")"
        response = get_json(
            LOJIC_ADDRESSES,
            {
                "where": where,
                "outFields": "PARCELID,LONGITUDE,LATITUDE",
                "returnGeometry": "false",
                "outSR": "4326",
                "f": "json",
            },
        )
        if response.get("error"):
            raise RuntimeError("LOJIC address-point lookup failed")
        for feature in response.get("features") or []:
            attributes = feature.get("attributes") or {}
            parcel = str(attributes.get("PARCELID") or "").strip().upper()
            latitude = number_or_none(attributes.get("LATITUDE"))
            longitude = number_or_none(attributes.get("LONGITUDE"))
            if parcel in batch and latitude is not None and longitude is not None:
                coordinates[parcel] = (latitude, longitude)
    return coordinates


def address_key(value):
    value = str(value or "").upper()
    for source, target in [
        ("SAINT", "ST"), ("STREET", "ST"), ("AVENUE", "AVE"), ("ROAD", "RD"),
        ("BOULEVARD", "BLVD"), ("DRIVE", "DR"), ("ALLEY", "ALY"), ("LANE", "LN"),
        ("PLACE", "PL"), ("COURT", "CT"),
    ]:
        value = re.sub(r"\\b" + source + r"\\b", target, value)
    return re.sub(r"[^A-Z0-9]", "", value)


def number_or_none(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def public_photo_url(row):
    """Return only a public, same-origin listing thumbnail URL; never download images."""
    raw = row.get("publicThumbImgUrl")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        url = urllib.parse.urlsplit(urllib.parse.urljoin(BASE, raw.strip()))
        if url.scheme != "https" or url.netloc != "public-lky.epropertyplus.com" or url.query or url.fragment:
            return None
        path = urllib.parse.unquote(url.path)
        if not re.fullmatch(r"/landmgmtpub/remote/public/property/viewImage/[0-9]+/[^/]+", path):
            return None
        if path.rsplit("/", 1)[-1] in {".", ".."} or any(ord(c) < 32 or ord(c) == 127 for c in path):
            return None
        return BASE + urllib.parse.quote(path, safe="/")
    except (TypeError, ValueError, UnicodeError):
        return None


def main():
    published = published_inventory()
    owner_counts = Counter(str(row.get("s_custom_0038") or "").strip().upper() or "UNSPECIFIED" for row in published)
    lba_rows = [
        row for row in published
        if str(row.get("s_custom_0038") or "").strip().upper() == "LBA"
    ]
    if not lba_rows:
        raise RuntimeError("The live portal returned no records owned by LBA; preserving previous snapshot")

    records = {}
    address_keys = set()
    status_counts = Counter()
    located_count = 0
    for row in lba_rows:
        parcel = str(row.get("parcelNumber") or "").strip()
        address = str(row.get("propertyAddress1") or "").strip()
        portal_status = str(row.get("currentStatus") or "").strip()
        if not parcel or not address or not portal_status:
            raise RuntimeError("An LBA portal record is missing its parcel, address, or status")
        owner_code = str(row.get("s_custom_0038") or "").strip().upper()
        latitude = number_or_none(row.get("latitude"))
        longitude = number_or_none(row.get("longitude"))
        has_location = latitude is not None and longitude is not None
        if has_location:
            located_count += 1
        status = "verified" if portal_status.casefold() == "available" else "program"
        status_counts[status] += 1
        address_keys.add(address_key(address))
        listing_url = API + "viewSummary?" + urllib.parse.urlencode({"parcelNumber": parcel})
        records[parcel] = {
            "parcel_id": parcel,
            "property_id": row.get("id"),
            "public_photo_url": public_photo_url(row),
            "address": address,
            "owner": "Louisville Landbank Authority",
            "owner_code": owner_code,
            "neighborhood": str(row.get("neighborhood") or "").strip(),
            "postal_code": str(row.get("postalCode") or "").strip(),
            "latitude": latitude,
            "longitude": longitude,
            "has_portal_coordinates": has_location,
            "coordinate_source": "LBA ePropertyPlus portal" if has_location else None,
            "portal_status": portal_status,
            "status": status,
            "reason": "The live LBA portal lists this property as Available" if status == "verified" else "The live LBA portal currently lists " + portal_status,
            "listing_url": listing_url,
            "current_property_url": listing_url,
            "inventory_type": row.get("inventoryType"),
            "property_class": row.get("propertyClass"),
            "zoning": row.get("zonedAs"),
            "building_square_feet": row.get("structureSquareFootage") or row.get("squareFootage"),
            "parcel_square_feet": row.get("parcelSquareFootage"),
            "year_built": row.get("yearBuilt"),
            "asking_price": row.get("askingPrice"),
            "current_assessment": row.get("currentAssessment"),
        }

    missing_coordinates = [
        parcel for parcel, record in records.items()
        if record["latitude"] is None or record["longitude"] is None
    ]
    fallback_coordinates = {}
    if missing_coordinates:
        try:
            fallback_coordinates = address_points_by_parcel(missing_coordinates)
        except Exception as error:
            print("LOJIC coordinate fallback unavailable: " + str(error), flush=True)
    for parcel, (latitude, longitude) in fallback_coordinates.items():
        records[parcel]["latitude"] = latitude
        records[parcel]["longitude"] = longitude
        records[parcel]["coordinate_source"] = "LOJIC public address point matched by parcel ID"

    resolved_count = sum(
        record["latitude"] is not None and record["longitude"] is not None
        for record in records.values()
    )

    result = {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "source": "Louisville & Jefferson County Landbank Authority ePropertyPlus live published inventory",
        "inventory_endpoint": API + "getPublishedProperties",
        "owner_filter": "Portal owner code s_custom_0038 = LBA",
        "published_total": len(published),
        "published_owner_counts": dict(owner_counts),
        "lba_published_total": len(lba_rows),
        "lba_unique_addresses": len(address_keys),
        "duplicate_lba_address_rows": len(lba_rows) - len(address_keys),
        "lba_with_portal_coordinates": located_count,
        "lba_without_portal_coordinates": len(lba_rows) - located_count,
        "lba_with_resolved_coordinates": resolved_count,
        "lba_without_resolved_coordinates": len(lba_rows) - resolved_count,
        "published_status_counts": dict(Counter(str(row.get("currentStatus") or "Unspecified") for row in published)),
        "counts": dict(status_counts),
        "source_rows": len(lba_rows),
        "unique_source_addresses": len(address_keys),
        "duplicate_source_rows": len(lba_rows) - len(address_keys),
        "records": records,
    }

    output = ROOT / "data" / "landbank-verification.json"
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(output)
    print(json.dumps({key: value for key, value in result.items() if key != "records"}, indent=2), flush=True)


if __name__ == "__main__":
    main()
