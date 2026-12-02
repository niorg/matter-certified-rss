"""Generate an RSS feed of newly Matter-certified products.

Data comes from the CSA Distributed Compliance Ledger (DCL), the official
public registry of Matter certifications, via its REST API. This replaces
scraping csa-iot.org, which blocks requests from GitHub Actions runners (403).
"""

import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from html import escape
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DCL_API = "https://on.dcl.csa-iot.org"
CSA_SEARCH_URL = "https://csa-iot.org/csa-iot_products/?p_keywords={}"
OUTPUT_FILE = "public/feed.xml"
MAX_ITEMS = 50
PAGE_SIZE = 5000
CERTIFIED_STATUS = 2  # softwareVersionCertificationStatus: 2 = certified, 3 = revoked

# Matter device type IDs -> (name, broad category). Names are from the Matter SDK's
# device definitions (project-chip/connectedhomeip, matter-devices.xml).
DEVICE_TYPES = {
    0x0100: ("On/Off Light", "Lighting"),
    0x0101: ("Dimmable Light", "Lighting"),
    0x010C: ("Color Temperature Light", "Lighting"),
    0x010D: ("Extended Color Light", "Lighting"),
    0x010A: ("On/Off Plug-in Unit", "Plugs & Outlets"),
    0x010B: ("Dimmable Plug-in Unit", "Plugs & Outlets"),
    0x010F: ("Mounted On/Off Control", "Switches & Controls"),
    0x0110: ("Mounted Dimmable Load Control", "Switches & Controls"),
    0x0103: ("On/Off Light Switch", "Switches & Controls"),
    0x0104: ("Dimmer Switch", "Switches & Controls"),
    0x0105: ("Color Dimmer Switch", "Switches & Controls"),
    0x000F: ("Generic Switch", "Switches & Controls"),
    0x0840: ("Control Bridge", "Switches & Controls"),
    0x0027: ("Mode Select", "Switches & Controls"),
    0x0015: ("Contact Sensor", "Sensors"),
    0x0106: ("Light Sensor", "Sensors"),
    0x0107: ("Occupancy Sensor", "Sensors"),
    0x0302: ("Temperature Sensor", "Sensors"),
    0x0305: ("Pressure Sensor", "Sensors"),
    0x0306: ("Flow Sensor", "Sensors"),
    0x0307: ("Humidity Sensor", "Sensors"),
    0x0850: ("On/Off Sensor", "Sensors"),
    0x002C: ("Air Quality Sensor", "Sensors"),
    0x0076: ("Smoke CO Alarm", "Sensors"),
    0x0041: ("Water Freeze Detector", "Sensors"),
    0x0043: ("Water Leak Detector", "Sensors"),
    0x0044: ("Rain Sensor", "Sensors"),
    0x0045: ("Soil Sensor", "Sensors"),
    0x0150: ("Ambient Context Sensor", "Sensors"),
    0x0152: ("Proximity Ranger", "Sensors"),
    0x0301: ("Thermostat", "Climate"),
    0x030A: ("Thermostat Controller", "Climate"),
    0x002B: ("Fan", "Climate"),
    0x0072: ("Room Air Conditioner", "Climate"),
    0x002D: ("Air Purifier", "Climate"),
    0x007D: ("Humidity Conditioner", "Climate"),
    0x0309: ("Heat Pump", "Climate"),
    0x050F: ("Water Heater", "Climate"),
    0x0202: ("Window Covering", "Covers & Closures"),
    0x0203: ("Window Covering Controller", "Covers & Closures"),
    0x0230: ("Closure", "Covers & Closures"),
    0x0231: ("Closure Panel", "Covers & Closures"),
    0x023E: ("Closure Controller", "Covers & Closures"),
    0x000A: ("Door Lock", "Locks"),
    0x000B: ("Door Lock Controller", "Locks"),
    0x0070: ("Refrigerator", "Appliances"),
    0x0071: ("Temperature Controlled Cabinet", "Appliances"),
    0x0073: ("Laundry Washer", "Appliances"),
    0x007C: ("Laundry Dryer", "Appliances"),
    0x0074: ("Robotic Vacuum Cleaner", "Appliances"),
    0x0075: ("Dishwasher", "Appliances"),
    0x0077: ("Cook Surface", "Appliances"),
    0x0078: ("Cooktop", "Appliances"),
    0x0079: ("Microwave Oven", "Appliances"),
    0x007A: ("Extractor Hood", "Appliances"),
    0x007B: ("Oven", "Appliances"),
    0x0142: ("Camera", "Cameras & Doorbells"),
    0x0143: ("Video Doorbell", "Cameras & Doorbells"),
    0x0144: ("Floodlight Camera", "Cameras & Doorbells"),
    0x0145: ("Snapshot Camera", "Cameras & Doorbells"),
    0x0146: ("Chime", "Cameras & Doorbells"),
    0x0147: ("Camera Controller", "Cameras & Doorbells"),
    0x0148: ("Doorbell", "Cameras & Doorbells"),
    0x0141: ("Audio Doorbell", "Cameras & Doorbells"),
    0x0140: ("Intercom", "Cameras & Doorbells"),
    0x0149: ("AV Analysis Node", "Cameras & Doorbells"),
    0x0022: ("Speaker", "Media"),
    0x0020: ("Streaming Audio Player", "Media"),
    0x0021: ("Casting Audio Player", "Media"),
    0x0023: ("Casting Video Player", "Media"),
    0x0028: ("Basic Video Player", "Media"),
    0x0029: ("Casting Video Client", "Media"),
    0x002A: ("Video Remote Control", "Media"),
    0x0024: ("Content App", "Media"),
    0x0510: ("Electrical Sensor", "Energy"),
    0x0511: ("Electrical Utility Meter", "Energy"),
    0x0514: ("Electrical Meter", "Energy"),
    0x0516: ("Electrical Circuit Breaker", "Energy"),
    0x0520: ("Auxiliary Load Switch", "Energy"),
    0x050C: ("EVSE", "Energy"),
    0x050D: ("Device Energy Management", "Energy"),
    0x0017: ("Solar Power", "Energy"),
    0x0018: ("Battery Storage", "Energy"),
    0x0011: ("Power Source", "Energy"),
    0x0040: ("Irrigation System", "Water"),
    0x0042: ("Water Valve", "Water"),
    0x0303: ("Pump", "Water"),
    0x0304: ("Pump Controller", "Water"),
    0x000E: ("Aggregator", "Bridges & Network"),
    0x0013: ("Bridged Node", "Bridges & Network"),
    0x0016: ("Root Node", "Bridges & Network"),
    0x0090: ("Network Infrastructure Manager", "Bridges & Network"),
    0x0091: ("Thread Border Router", "Bridges & Network"),
    0x0019: ("Secondary Network Interface", "Bridges & Network"),
}


def make_session():
    session = requests.Session()
    retry = Retry(total=5, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = "matter-certified-rss"
    return session


def fetch_all(session, path, list_key):
    """Fetch every record of a paginated DCL list endpoint."""
    records, next_key = [], None
    while True:
        params = {"pagination.limit": PAGE_SIZE}
        if next_key:
            params["pagination.key"] = next_key
        response = session.get(f"{DCL_API}{path}", params=params, timeout=60)
        response.raise_for_status()
        data = response.json()
        records.extend(data.get(list_key) or [])
        next_key = (data.get("pagination") or {}).get("next_key")
        if not next_key:
            return records


def format_spec_version(value):
    """Decode a Matter specification version (e.g. 0x01040200 -> '1.4.2')."""
    if not value:
        return "N/A"
    major, minor, dot = (value >> 24) & 0xFF, (value >> 16) & 0xFF, (value >> 8) & 0xFF
    return f"{major}.{minor}.{dot}" if dot else f"{major}.{minor}"


def parse_date(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def group_certifications(certifications):
    """Collapse members of the same family certified on the same day into one entry.

    Portfolio/family certifications can add dozens of near-identical variants at
    once, which would otherwise flood the feed.
    """
    groups = {}
    for cert in certifications:
        if cert.get("familyId"):
            key = ("family", cert["vid"], cert["familyId"], cert["date"])
        else:
            key = ("single", cert["cDCertificateId"], cert["vid"], cert["pid"])
        groups.setdefault(key, []).append(cert)
    # A family's "parent" record is the most representative one, so put it first.
    for members in groups.values():
        members.sort(key=lambda c: (c.get("parentChild") != "parent", c["pid"]))
    return sorted(groups.values(), key=lambda g: g[0]["date"], reverse=True)


def find_model(certs, models):
    return next((models[(c["vid"], c["pid"])] for c in certs if (c["vid"], c["pid"]) in models), {})


def describe_device_type(device_type_id):
    """Return (device type name, category) for a Matter device type ID."""
    if device_type_id is None:
        return None, None
    name, category = DEVICE_TYPES.get(device_type_id, (None, None))
    return name or f"Device type 0x{device_type_id:04X}", category or "Other"


def build_item(group, vendors, models, families):
    lead = group[0]
    vendor = vendors.get(lead["vid"], {})
    vendor_name = vendor.get("companyPreferredName") or vendor.get("vendorName") or f"Vendor 0x{lead['vid']:04X}"

    # Not every certified product has model info on the ledger; use the first member that does.
    model = find_model(group, models)
    product_name = model.get("productName") or model.get("productLabel")

    # Family members share a device type, so borrow it from a sibling certified earlier if needed.
    type_source = model or find_model(families.get((lead["vid"], lead.get("familyId")), []), models)
    device_type, category = describe_device_type(type_source.get("deviceTypeId"))

    title = f"{vendor_name}: {product_name or 'Matter product'}"
    if len(group) > 1:
        extra = len(group) - 1
        title += f" (+{extra} variant{'s' if extra > 1 else ''})"

    details = [
        ("Vendor", vendor_name),
        ("Product", product_name),
        ("Device type", f"{device_type} ({category})" if device_type else "Unknown"),
        ("Product label", model.get("productLabel")),
        ("Part number", model.get("partNumber")),
        ("Certificate ID", ", ".join(c["cDCertificateId"] for c in group)),
        ("Certification route", lead.get("certificationRoute")),
        ("Program type", lead.get("programType")),
        ("Family ID", lead.get("familyId")),
        ("Software version", lead.get("softwareVersionString")),
        ("Transport interface", lead.get("transport")),
        ("Specification version", format_spec_version(lead.get("specificationVersion"))),
        ("Vendor ID / Product ID", f"0x{lead['vid']:04X} / 0x{lead['pid']:04X}"),
        ("Product page", model.get("productUrl")),
        ("User manual", model.get("userManualUrl")),
    ]
    description = "<br>".join(
        f"{escape(label)}: {escape(str(value))}" for label, value in details if value and value != "-"
    )

    return {
        "title": title,
        "link": CSA_SEARCH_URL.format(quote(lead["cDCertificateId"])),
        "description": description,
        "pubDate": format_datetime(parse_date(lead["date"]), usegmt=True),
        "guid": lead["cDCertificateId"],
        "category": category,
    }


def build_rss(items):
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Matter Certified Products Feed"
    ET.SubElement(channel, "link").text = "https://csa-iot.org/csa-iot_products/"
    ET.SubElement(channel, "description").text = (
        "Newly Matter-certified products, from the CSA Distributed Compliance Ledger."
    )
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(datetime.now(timezone.utc), usegmt=True)

    for item in items:
        node = ET.SubElement(channel, "item")
        ET.SubElement(node, "title").text = item["title"]
        ET.SubElement(node, "link").text = item["link"]
        ET.SubElement(node, "description").text = item["description"]
        ET.SubElement(node, "pubDate").text = item["pubDate"]
        ET.SubElement(node, "guid", isPermaLink="false").text = item["guid"]
        if item["category"]:
            ET.SubElement(node, "category").text = item["category"]

    ET.indent(rss)
    return ET.tostring(rss, encoding="utf-8", xml_declaration=True)


def main():
    session = make_session()
    certifications = [
        c
        for c in fetch_all(session, "/dcl/compliance/compliance-info", "complianceInfo")
        if c.get("certificationType") == "matter"
        and c.get("softwareVersionCertificationStatus") == CERTIFIED_STATUS
        and c.get("date")
    ]
    if not certifications:
        sys.exit("No certifications returned by the DCL; not publishing an empty feed.")

    # The DCL is slow per request (~5s) but fast per record, so bulk-fetch everything.
    vendors = {v["vendorID"]: v for v in fetch_all(session, "/dcl/vendorinfo/vendors", "vendorInfo")}
    models = {(m["vid"], m["pid"]): m for m in fetch_all(session, "/dcl/model/models", "model")}

    families = {}
    for cert in certifications:
        if cert.get("familyId"):
            families.setdefault((cert["vid"], cert["familyId"]), []).append(cert)

    groups = group_certifications(certifications)[:MAX_ITEMS]
    items = [build_item(group, vendors, models, families) for group in groups]

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "wb") as f:
        f.write(build_rss(items))
    print(f"RSS feed created: {OUTPUT_FILE} ({len(items)} items from {len(certifications)} certifications)")


if __name__ == "__main__":
    main()
