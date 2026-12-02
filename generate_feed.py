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


def build_item(group, vendors, models):
    lead = group[0]
    vendor = vendors.get(lead["vid"], {})
    vendor_name = vendor.get("companyPreferredName") or vendor.get("vendorName") or f"Vendor 0x{lead['vid']:04X}"

    # Not every certified product has model info on the ledger; use the first member that does.
    model = next((models[(c["vid"], c["pid"])] for c in group if (c["vid"], c["pid"]) in models), {})
    product_name = model.get("productName") or model.get("productLabel")

    title = f"{vendor_name}: {product_name or 'Matter product'}"
    if len(group) > 1:
        extra = len(group) - 1
        title += f" (+{extra} variant{'s' if extra > 1 else ''})"

    details = [
        ("Vendor", vendor_name),
        ("Product", product_name),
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

    groups = group_certifications(certifications)[:MAX_ITEMS]
    items = [build_item(group, vendors, models) for group in groups]

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "wb") as f:
        f.write(build_rss(items))
    print(f"RSS feed created: {OUTPUT_FILE} ({len(items)} items from {len(certifications)} certifications)")


if __name__ == "__main__":
    main()
