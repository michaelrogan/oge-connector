"""
OGE 278e Holdings Extractor MCP Connector (SRC-OGE)
===================================================

A Model Context Protocol server for reading U.S. Office of Government Ethics
Form 278e public financial disclosures. It serves SRC-OGE for the P2P framework's
P0 trigger: a nominee/appointee holding equity in a company they would regulate
is the "conflict = thesis" long signal.

WHY AN EXTRACTOR (not an auto-monitor): SRC-OGE is MANUAL_PORTAL — there is no
public OGE API. Disclosures are released per-nominee as PDFs via the OGE portal,
and discovery is manual ("OGE portal / web search," per the blueprint). This
connector automates the valuable half: you give it the URL of a nominee's 278e
PDF (found on the portal or via search), and it extracts the holdings so the
conflict read can be run.

Tools:
  * extract_holdings    -> filer metadata + every asset line carrying a value
                           bracket, with a best-effort direct-equity flag
  * find_equity_conflicts-> narrows to likely DIRECT company-equity holdings
                           (non-fund), the P2P conflict candidates, by value
  * extract_text        -> raw disclosure text (optionally only lines containing
                           a keyword) — the always-works fallback for reading

No API key. Works on text-based 278e PDFs (the Integrity system's output). Scanned
/ image-only PDFs are detected and flagged (they would need OCR). PIT note: OGE
triggers are event-driven; snapshot the PDF + filer+date for backtests.

Transports: stdio (default) or streamable-http (MCP_TRANSPORT=http -> /mcp).
"""

from __future__ import annotations

import io
import os
import re
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

try:
    import pdfplumber
except Exception:  # pragma: no cover
    pdfplumber = None

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

MAX_BYTES = int(os.environ.get("OGE_MAX_PDF_BYTES", str(40 * 1024 * 1024)))

_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
mcp = FastMCP("oge-278e", transport_security=_security)

# Standardized OGE value brackets (for reference + detection).
VALUE_BRACKETS = [
    "None (or less than $1,001)", "$1,001 - $15,000", "$15,001 - $50,000",
    "$50,001 - $100,000", "$100,001 - $250,000", "$250,001 - $500,000",
    "$500,001 - $1,000,000", "$1,000,001 - $5,000,000",
    "$5,000,001 - $25,000,000", "$25,000,001 - $50,000,000", "Over $50,000,000",
]
# Matches "$1,001 - $15,000", "Over $50,000,000", en/em dashes too.
_BRACKET = re.compile(
    r"(Over\s*\$[\d,]{3,}|\$[\d,]{2,}\s*[\-\u2013\u2014]\s*\$[\d,]{2,})")
_LINE_NO = re.compile(r"^\s*\d{1,3}[\.\)]?\s+")
# Company / direct-equity hints in an asset description.
_EQUITY_HINT = re.compile(
    r"\b(Inc|Incorporated|Corp|Corporation|Co|Company|Ltd|LLC|PLC|N\.?V|"
    r"S\.?A|AG|Holdings|Group|common stock|preferred stock)\b", re.IGNORECASE)
# Ticker in parentheses, e.g. "(AAPL)" — checked separately (a space-then-"(" is
# not a regex word boundary, so this must not be wrapped in \b).
_TICKER = re.compile(r"\([A-Z]{1,5}\)")
# Diversified / not-a-direct-conflict hints.
_FUND_HINT = re.compile(
    r"\b(Fund|ETF|Index|Mutual|401\(k\)|IRA|Roth|Vanguard|Fidelity|"
    r"diversified|money market|Treasur|bond fund|EIF)\b", re.IGNORECASE)


# ----------------------------------------------------------------------------
# Fetch + PDF -> text
# ----------------------------------------------------------------------------

async def _download(url: str) -> bytes:
    u = url.strip()
    if not u.lower().startswith(("http://", "https://")):
        raise RuntimeError("Provide a full http(s) URL to a 278e PDF.")
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True,
                                 headers={"User-Agent": "oge-278e-mcp/1.0"}) as c:
        r = await c.get(u)
    if r.status_code >= 400:
        raise RuntimeError(f"Download failed (HTTP {r.status_code}).")
    data = r.content or b""
    if len(data) > MAX_BYTES:
        raise RuntimeError("PDF exceeds size limit.")
    if not data[:5].startswith(b"%PDF"):
        raise RuntimeError("That URL did not return a PDF (looks like HTML or "
                           "another type). Give the DIRECT link to the 278e PDF.")
    return data


def _pages(data: bytes) -> list[str]:
    if pdfplumber is None:
        raise RuntimeError("pdfplumber not installed.")
    out = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for pg in pdf.pages:
            try:
                out.append(pg.extract_text(layout=True) or "")
            except Exception:
                out.append(pg.extract_text() or "")
    return out


def _is_scanned(pages: list[str]) -> bool:
    chars = sum(len(p) for p in pages)
    return bool(pages) and chars < 40 * len(pages)


# ----------------------------------------------------------------------------
# Pure parsing helpers (unit-tested directly)
# ----------------------------------------------------------------------------

def _metadata(text: str) -> dict:
    def grab(label: str) -> str | None:
        m = re.search(label + r"\s*[:\-]?\s*(.+)", text, re.IGNORECASE)
        return m.group(1).strip()[:160] if m else None
    rtype = None
    for t in ("Nominee", "New Entrant", "Annual", "Termination", "Candidate"):
        if re.search(r"\b" + re.escape(t) + r"\b", text):
            rtype = t
            break
    return {
        "filer": grab(r"Name") or grab(r"Filer"),
        "position": grab(r"Position") or grab(r"Title"),
        "agency": grab(r"Agency"),
        "report_type": rtype,
        "date": grab(r"Date of Appointment") or grab(r"Filed") or grab(r"Period"),
    }


def _is_direct_equity(desc: str, eif: str | None = None) -> bool:
    if not desc:
        return False
    if eif == "Y":            # excepted investment fund = diversified, not a direct holding
        return False
    if _FUND_HINT.search(desc):
        return False
    return bool(_EQUITY_HINT.search(desc) or _TICKER.search(desc))


def _parse_holdings(text: str) -> list[dict]:
    """Find every line carrying a value bracket; treat text before the first
    bracket as the asset description. Robust to layout variation."""
    holdings = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        brs = list(_BRACKET.finditer(line))
        if not brs:
            continue
        first = brs[0]
        desc = line[:first.start()]
        desc = _LINE_NO.sub("", desc).strip(" .\t|")
        # collapse runs of spaces left by layout extraction
        desc = re.sub(r"\s{2,}", " ", desc).strip()
        # The EIF column is a lone trailing Y/N right before the value bracket.
        eif = None
        m_eif = re.search(r"\s([YN])$", desc)
        if m_eif:
            eif = m_eif.group(1)
            desc = desc[:m_eif.start()].strip()
        if not desc or len(desc) < 2:
            continue
        value = first.group(0)
        value = re.sub(r"\s*([\-\u2013\u2014])\s*", " - ", value)
        holdings.append({
            "asset": desc[:200],
            "value_bracket": value,
            "eif": eif,
            "extra_brackets": [b.group(0) for b in brs[1:]] or None,
            "likely_direct_equity": _is_direct_equity(desc, eif),
            "raw_line": re.sub(r"\s{2,}", " ", line).strip()[:300],
        })
    return holdings


# ----------------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------------

@mcp.tool()
async def extract_holdings(pdf_url: str) -> dict:
    """Extract filer info + asset holdings from a 278e PDF.

    Args:
        pdf_url: Direct URL to a nominee's OGE Form 278e PDF.
    Returns:
        Filer metadata, all asset lines carrying a value bracket (with a
        best-effort direct-equity flag), and a scanned-PDF flag.
    """
    try:
        data = await _download(pdf_url)
        pages = _pages(data)
    except RuntimeError as e:
        return {"pdf_url": pdf_url, "found": False, "note": str(e)}
    if _is_scanned(pages):
        return {"pdf_url": pdf_url, "found": False, "scanned": True,
                "note": "This looks like a scanned/image PDF — little extractable "
                        "text. It would need OCR; I can't read holdings from it."}
    text = "\n".join(pages)
    holdings = _parse_holdings(text)
    meta = _metadata(text)
    direct = [h for h in holdings if h["likely_direct_equity"]]
    if not holdings:
        return {"pdf_url": pdf_url, "found": False, "metadata": meta,
                "note": "No value-bracketed asset lines detected. The layout may "
                        "be unusual — use extract_text to read it directly.",
                "pages": len(pages)}
    return {
        "pdf_url": pdf_url, "found": True, "metadata": meta,
        "asset_count": len(holdings),
        "likely_direct_equity_count": len(direct),
        "holdings": holdings,
        "note": "value_bracket = OGE standardized range. likely_direct_equity is "
                "a heuristic flag for named-company holdings (vs. funds). Judge "
                "'conflict' against the nominee's prospective role — that's the "
                "P2P 'equity in a regulated company' read.",
        "pit_note": "Event-driven; snapshot the PDF + filer+date for backtesting "
                    "entry timing vs. the nomination.",
    }


@mcp.tool()
async def find_equity_conflicts(pdf_url: str) -> dict:
    """Narrow a 278e to likely DIRECT company-equity holdings (conflict candidates).

    Filters out funds/diversified vehicles to surface named-company positions —
    the P2P "conflict = thesis" candidates.

    Args:
        pdf_url: Direct URL to the 278e PDF.
    Returns:
        Likely direct company-equity holdings with value brackets.
    """
    res = await extract_holdings(pdf_url)
    if not res.get("found"):
        return res
    direct = [h for h in res["holdings"] if h["likely_direct_equity"]]
    if not direct:
        return {"pdf_url": pdf_url, "found": True, "metadata": res["metadata"],
                "direct_equity_holdings": [],
                "note": "No direct named-company equities detected (holdings look "
                        "like funds/diversified). Lower conflict signal — but "
                        "double-check with extract_holdings / extract_text."}
    return {
        "pdf_url": pdf_url, "found": True, "metadata": res["metadata"],
        "direct_equity_count": len(direct),
        "direct_equity_holdings": direct,
        "note": "Heuristic: named-company holdings, funds excluded. Cross each "
                "against the nominee's prospective agency/sector to judge "
                "'equity in a regulated company' (P2P P0 trigger).",
    }


@mcp.tool()
async def extract_text(pdf_url: str, contains: str | None = None,
                       max_chars: int = 20000) -> dict:
    """Raw text of a 278e PDF — the always-works fallback for reading directly.

    Args:
        pdf_url: Direct URL to the 278e PDF.
        contains: If set, return only lines containing this substring
                  (case-insensitive) — e.g. a company name or "Part 6".
        max_chars: Cap on returned characters (default 20000).
    Returns:
        The disclosure text (filtered if `contains` given).
    """
    try:
        data = await _download(pdf_url)
        pages = _pages(data)
    except RuntimeError as e:
        return {"pdf_url": pdf_url, "found": False, "note": str(e)}
    if _is_scanned(pages):
        return {"pdf_url": pdf_url, "found": False, "scanned": True,
                "note": "Scanned/image PDF — no extractable text (needs OCR)."}
    text = "\n".join(pages)
    if contains:
        c = contains.lower()
        text = "\n".join(ln for ln in text.splitlines() if c in ln.lower())
        if not text:
            return {"pdf_url": pdf_url, "found": False,
                    "note": f"No lines contain '{contains}'."}
    truncated = len(text) > max_chars
    return {"pdf_url": pdf_url, "found": True, "pages": len(pages),
            "filtered_by": contains, "truncated": truncated,
            "text": text[:max_chars]}


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    print(f"[oge-278e] build-1 | dns_rebinding_protection="
          f"{_security.enable_dns_rebinding_protection} | "
          f"pdfplumber={'ok' if pdfplumber else 'MISSING'} | no_key | "
          f"transport={os.environ.get('MCP_TRANSPORT', 'stdio')}",
          file=sys.stderr, flush=True)
    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    if transport in ("http", "streamable-http", "streamable_http"):
        mcp.settings.host = os.environ.get("HOST", "0.0.0.0")
        mcp.settings.port = int(os.environ.get("PORT", "8000"))
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
