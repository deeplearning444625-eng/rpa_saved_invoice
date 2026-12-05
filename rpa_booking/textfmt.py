"""Commodity Description text - ONE place for step5, step6 and the dashboard (no other imports).

    INV.NO <invoice> DD:<dd-MMM-yyyy> SEASON:<season> <product1>/<product2>/...
"""
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def dd_text(date: str) -> str:
    """2026-10-19 -> 19-OCT-2026 (ValueError when the date is not yyyy-MM-dd)."""
    try:
        y, m, d = date.split("-")
        return f"{int(d):02d}-{MONTHS[int(m) - 1]}-{y}"
    except (ValueError, IndexError):
        raise ValueError(f"Bad date {date!r}: use YYYY-MM-DD (e.g. 2026-12-17)")


def join_products(value: str) -> str:
    """'A / B/C' -> 'A/B/C' (no spaces around '/', empty parts dropped)."""
    parts = [x.strip() for x in (value or "").split("/")]
    return "/".join(x for x in parts if x)


def combine_products(products) -> str:
    """Every different product once, first-seen order -> 'A/B/C' (text for the top PO)."""
    seen, out = set(), []
    for prod in products:
        for part in join_products(prod).split("/"):
            if part and part.upper() not in seen:
                seen.add(part.upper())
                out.append(part)
    return "/".join(out)


def commodity_text(invoice: str, date: str, season: str, product: str, prefix: str = "INV.NO") -> str:
    invoice = (invoice or "").strip()
    prefix = (prefix or "").strip()
    if prefix and not invoice.upper().startswith(prefix.upper()):
        invoice = f"{prefix} {invoice}"                 # INV.NO SC260540
    return f"{invoice} DD:{dd_text(date)} SEASON:{season} {join_products(product)}"
