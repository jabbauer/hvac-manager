"""Dated Nicor Rate 1 components and the account's marginal estimate."""

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from pypdf import PdfReader

ROOT = "https://www.nicorgas.com/content/dam/southern-co-gas/nicor-gas/docs/rates-and-riders/"
PDF_LIMIT = 4 * 1024 * 1024
DOWNLOAD_REVISION = 1
DOCUMENTS = {
    "distribution": "nicor-rate-1.pdf",
    "supply": "nicor-rider-6-info.pdf",
    "balancing": "nicor-rider-38-info.pdf",
    "environment": "nicor-rider-12-info.pdf",
    "efficiency": "nicor-rider-30-info.pdf",
    "tax_adjustment": "nicor-rider-3-info.pdf",
}
COMPONENTS = (*DOCUMENTS, "municipal", "utility_fund", "state_tax")
DATE = r"([A-Za-z]+\s+\d{1,2},\s*\d{4})"
RATE = r"(\(?[+-]?\d+(?:\.\d+)?\)?)\s*¢"
RESIDENTIAL = {
    "environment": "Environmental Cost Recovery",
    "efficiency": "Energy Efficiency Plan Cost Recovery",
    "tax_adjustment": "Invested Capital Tax Adjustment",
}


@dataclass(frozen=True)
class Component:
    component: str
    rate: Decimal
    effective_from: date
    retrieved_at: datetime | None
    source_url: str
    verification_status: str
    confirmed_through: date | None = None

    def view(self):
        return {
            "component": self.component,
            "rate": str(self.rate),
            "percentage" if self.component == "utility_fund" else "usd_per_therm": str(
                self.rate * 100 if self.component == "utility_fund" else self.rate
            ),
            "unit": "fraction" if self.component == "utility_fund" else "USD/therm",
            "effective_from": self.effective_from.isoformat(),
            "retrieved_at": self.retrieved_at.isoformat()
            if self.retrieved_at
            else None,
            "source_url": self.source_url,
            "verification_status": self.verification_status,
            "confirmed_through": self.confirmed_through.isoformat()
            if self.confirmed_through
            else None,
        }


async def download_pdf(session, url):
    """Read a bounded response to completion before passing it to the parser."""
    pdf = bytearray()
    async with asyncio.timeout(15), session.get(url) as response:
        response.raise_for_status()
        if response.status != 200:
            raise ValueError("Nicor document response is not a complete download")
        async for chunk in response.content.iter_chunked(64 * 1024):
            if len(pdf) + len(chunk) > PDF_LIMIT:
                raise ValueError("Nicor document exceeds size limit")
            pdf.extend(chunk)
    if not pdf.startswith(b"%PDF-") or not pdf.rstrip().endswith(b"%%EOF"):
        raise ValueError("Nicor document is incomplete or is not a PDF")
    return bytes(pdf)


def parse_pdf(component, pdf, retrieved):
    reader = PdfReader(BytesIO(pdf))
    return parse_component(
        component, [page.extract_text() or "" for page in reader.pages], retrieved
    )


def parse_component(component, pages, retrieved):
    for page in pages:
        line = " ".join(page.split())
        if component == "distribution":
            if not re.search(r"Rate\s+1\s+Residential Service", line, re.I):
                continue
            value = re.search(
                r"Distribution Charge\s+" + RATE + r"\s+per therm", line, re.I
            )
            effective = re.search(
                r"Filed with the Illinois Commerce Commission[^()]+?Effective\s+"
                + DATE,
                line,
                re.I,
            )
        elif component == "supply":
            if not re.search(r"Rider\s+6\.?\s+Gas Supply Cost", line, re.I):
                continue
            value = re.search(
                r"Gas Charge Residential\s*\(GCR\)\s*=\s*" + RATE, line, re.I
            )
            effective = re.search(
                r"Effective with Service Rendered on and after\s+" + DATE, line, re.I
            )
        elif component == "balancing":
            if not re.search(r"Rate\s+1\s+Rate\s+4\s+Rate\s+74", line, re.I):
                continue
            value = re.search(
                r"Volume Balancing Adjustment per Therm\s+" + RATE, line, re.I
            )
            effective = re.search(
                r"Effective with Service Rendered on or after\s+" + DATE, line, re.I
            )
        elif component in RESIDENTIAL:
            if not re.search(
                r"\(1\)\s+RESIDENTIAL CUSTOMER\s*\(RATE\s+1\)", line, re.I
            ):
                continue
            if not re.search(r"Basic Charge per Therm", line, re.I):
                continue
            value = re.search(r"3\s+Total Charge\s+" + RATE, line, re.I)
            effective = re.search(
                RESIDENTIAL[component]
                + r" Effective with Service Rendered on or after\s+"
                + DATE,
                line,
                re.I,
            )
        else:
            raise ValueError(f"Unsupported Nicor document {component}")
        if value and effective:
            raw = value[1]
            digits = (
                "-" + raw[1:-1] if raw.startswith("(") and raw.endswith(")") else raw
            )
            rate = Decimal(digits) / 100
            start = datetime.strptime(effective[1].upper(), "%B %d, %Y").date()
            return Component(
                component,
                rate,
                start,
                retrieved,
                ROOT + DOCUMENTS[component],
                "verified",
                confirmed_through=max(retrieved.date(), start),
            )
    raise ValueError(f"Missing dated residential {component} row")


def seed_components():
    return [
        Component(
            key,
            Decimal(rate),
            effective,
            None,
            ROOT + DOCUMENTS[key],
            "verified",
            date(2026, 11, 16),
        )
        for key, rate, effective in (
            ("supply", ".31", date(2026, 11, 1)),
            ("distribution", ".3459", date(2026, 11, 16)),
        )
    ]


def merge_component(versions, component):
    return [
        row
        for row in versions
        if (row.component, row.effective_from)
        != (
            component.component,
            component.effective_from,
        )
    ] + [component]


def select_rates(day, versions, overrides=(), failures=()):
    selected = []
    for key in COMPONENTS:
        applicable = [
            row
            for row in versions
            if row.component == key and row.effective_from <= day
        ]
        manual = [
            row
            for row in overrides
            if row["component"] == key
            and date.fromisoformat(row["effective_from"]) <= day
        ]
        if manual:
            item = max(manual, key=lambda row: row["effective_from"])
            selected.append(
                Component(
                    key,
                    Decimal(item["rate"]),
                    date.fromisoformat(
                        item["effective_from"],
                    ),
                    None,
                    "",
                    "manual estimate" if key == "state_tax" else "manual",
                )
            )
        elif applicable:
            item = max(applicable, key=lambda row: row.effective_from)
            if (
                key in failures
                or item.confirmed_through
                and day > item.confirmed_through
            ):
                item = replace(item, verification_status="retained estimate")
            selected.append(item)
    return selected


def marginal(records):
    rates = {row.component: row.rate for row in records}
    if not all(key in rates for key in COMPONENTS):
        return None
    variable = sum(rates[key] for key in DOCUMENTS)
    return (
        variable * (1 + rates["utility_fund"]) + rates["municipal"] + rates["state_tax"]
    )
