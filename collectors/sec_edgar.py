"""SEC EDGAR Form 4 collector — corporate insider trades."""
import re
import xml.etree.ElementTree as ET
from datetime import datetime

from collectors.base_collector import BaseCollector
from database import open_db
from engine.models import EventSource, RawEvent, TradeDirection

# ── EDGAR endpoints ──────────────────────────────────────────────────────────
_ATOM_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=4&dateb=&owner=include&count=40"
    "&search_text=&output=atom"
)
_ATOM_NS = "http://www.w3.org/2005/Atom"
_EDGAR_NS = "https://www.sec.gov/Archives/edgar"

# Transaction codes → direction
_BUY_CODES = {"P", "A"}          # Open-market purchase, Award/grant
_SELL_CODES = {"S", "D", "F"}    # Open-market sale, Disposition, Tax withholding


def _text(elem, path: str) -> str:
    """findtext with empty-string fallback."""
    return (elem.findtext(path) or "").strip()


def _float_val(elem, tag: str) -> float | None:
    """Extract <tag><value>N</value></tag> pattern or plain <tag>N</tag>."""
    raw = elem.findtext(f".//{tag}/value") or elem.findtext(f".//{tag}")
    if raw:
        try:
            return float(raw.replace(",", ""))
        except ValueError:
            pass
    return None


def _parse_role(rel_elem) -> str:
    if rel_elem is None:
        return "Insider"
    title = _text(rel_elem, "officerTitle")
    if title:
        return title
    tags = [
        ("isDirector", "Director"),
        ("isOfficer", "Officer"),
        ("isTenPercentOwner", "10% Owner"),
    ]
    parts = [label for tag, label in tags if _text(rel_elem, tag) == "1"]
    return ", ".join(parts) or "Insider"


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            continue
    return None


class SECEdgarCollector(BaseCollector):
    name = "sec_edgar"
    _rate_limit_delay = 0.15   # ~6 req/s — within SEC's 10 req/s ceiling

    # ── public ──────────────────────────────────────────────────────────────

    def collect(self) -> list[RawEvent]:
        """Return Form 4 events not yet stored in the DB."""
        seen = self._seen_accessions()
        events: list[RawEvent] = []

        resp = self._get(_ATOM_URL)
        root = ET.fromstring(resp.text)

        for entry in root.findall(f"{{{_ATOM_NS}}}entry"):
            accession = self._accession_from_entry(entry)
            if not accession or accession in seen:
                continue

            filing_href = entry.findtext(f"{{{_EDGAR_NS}}}filing-href") or ""
            filed_date = entry.findtext(f"{{{_EDGAR_NS}}}filing-date")

            try:
                new = self._process_filing(accession, filing_href, filed_date)
                events.extend(new)
            except Exception as exc:
                self.logger.warning("Skipping %s: %s", accession, exc)

        self.logger.info("Collected %d new Form 4 event(s)", len(events))
        return events

    # ── private helpers ──────────────────────────────────────────────────────

    def _seen_accessions(self) -> set[str]:
        with open_db() as conn:
            rows = conn.execute(
                "SELECT json_extract(metadata, '$.accession_number') "
                "FROM raw_events WHERE source = ?",
                (EventSource.SEC_FORM4.value,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def _accession_from_entry(self, entry) -> str | None:
        """<id>urn:tag:sec.gov,2008:accession-number=0001234567-24-000001</id>"""
        id_text = entry.findtext(f"{{{_ATOM_NS}}}id") or ""
        m = re.search(r"accession-number=([\d\-]+)", id_text)
        return m.group(1) if m else None

    def _process_filing(
        self, accession: str, filing_href: str, filed_date_str: str | None
    ) -> list[RawEvent]:
        cik, acc_dashes = self._parse_href(filing_href)
        if not cik:
            return []
        xml_name = self._find_xml_filename(cik, acc_dashes)
        if not xml_name:
            return []
        acc_nodash = acc_dashes.replace("-", "")
        xml_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{xml_name}"
        )
        resp = self._get(xml_url)
        return self._parse_form4_xml(resp.text, accession, filed_date_str)

    def _parse_href(self, href: str) -> tuple[str, str]:
        """Extract (cik, accession-with-dashes) from an EDGAR filing href."""
        m = re.search(r"/Archives/edgar/data/(\d+)/([\d\-]+)/", href)
        return (m.group(1), m.group(2)) if m else ("", "")

    def _find_xml_filename(self, cik: str, acc_dashes: str) -> str | None:
        """Fetch the filing's index.json and return the Form 4 XML filename."""
        acc_nodash = acc_dashes.replace("-", "")
        url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/index.json"
        )
        try:
            resp = self._get(url)
            for item in resp.json().get("directory", {}).get("item", []):
                if item.get("type") == "4" and item.get("name", "").endswith(".xml"):
                    return item["name"]
        except Exception as exc:
            self.logger.debug("index.json failed for %s/%s: %s", cik, acc_dashes, exc)
        return None

    def _parse_form4_xml(
        self, xml_text: str, accession: str, filed_date_str: str | None
    ) -> list[RawEvent]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            self.logger.warning("XML parse error (%s): %s", accession, exc)
            return []

        ticker = _text(root, ".//issuerTradingSymbol").upper()
        if not ticker:
            return []

        issuer_name = _text(root, ".//issuerName")
        actor = _text(root, ".//rptOwnerName")
        actor_role = _parse_role(root.find(".//reportingOwnerRelationship"))
        filed_at = _parse_dt(filed_date_str) or datetime.utcnow()

        events: list[RawEvent] = []
        for txn in root.findall(".//nonDerivativeTransaction"):
            code = _text(txn, ".//transactionCode").upper()
            if code not in (_BUY_CODES | _SELL_CODES):
                continue   # skip gifts, option exercises, etc.

            direction = TradeDirection.BUY if code in _BUY_CODES else TradeDirection.SELL
            shares = _float_val(txn, "transactionShares")
            price = _float_val(txn, "transactionPricePerShare")
            amount_usd = (shares * price) if (shares and price) else None
            trade_date = _parse_dt(_text(txn, ".//transactionDate/value"))

            events.append(
                RawEvent(
                    source=EventSource.SEC_FORM4,
                    ticker=ticker,
                    direction=direction,
                    amount_usd=amount_usd,
                    actor=actor,
                    actor_role=actor_role,
                    trade_date=trade_date,
                    filed_at=filed_at,
                    metadata={
                        "accession_number": accession,
                        "issuer_name": issuer_name,
                        "transaction_code": code,
                        "shares": shares,
                        "price_per_share": price,
                        "shares_after": _float_val(txn, "sharesOwnedFollowingTransaction"),
                    },
                )
            )

        return events


# ═══════════════════════════════════════════════════════════════════════════════
# SEC 13F — Institutional hedge fund quarterly holdings
# ═══════════════════════════════════════════════════════════════════════════════

_ATOM_13F_URL = (
    "https://www.sec.gov/cgi-bin/browse-edgar"
    "?action=getcurrent&type=13F-HR&dateb=&owner=include&count=40"
    "&search_text=&output=atom"
)
_TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
_IT_NS = "http://www.sec.gov/edgar/document/thirteenf/informationtable"

# Module-level cache: loaded once per process on first 13F run.
_ticker_map: dict[str, str] = {}
_ticker_map_loaded: bool = False

_STRIP_WORDS = frozenset({
    "INC", "CORP", "CO", "LTD", "LLC", "PLC", "NV", "SA", "AG", "SE",
    "LP", "FUND", "ETF", "TRUST", "THE", "OF", "AND", "GROUP",
})

# New-position minimum: only create BUY events for first-time holdings above this.
# Prevents flooding the DB on the very first run when all positions look "new".
_NEW_POSITION_MIN_USD = 5_000_000
_CHANGE_THRESHOLD_PCT = 20.0   # ±20% change in shares triggers a BUY/SELL event
_MIN_HOLDING_USD      = 1_000_000   # below this we ignore entirely


def _norm_name(name: str) -> str:
    """Canonical key: uppercase, strip punctuation, remove entity suffixes.

    "APPLE INC"       → "APPLE"
    "Amazon.com Inc." → "AMAZONCOM"
    "NVIDIA CORP"     → "NVIDIA"
    """
    s = re.sub(r"[^A-Z0-9]", " ", name.upper())
    words = [w for w in s.split() if w and w not in _STRIP_WORDS]
    return "".join(words)


def _it(tag: str) -> str:
    """Namespace-qualified tag for the 13F information table XML."""
    return f"{{{_IT_NS}}}{tag}"


class SEC13FCollector(BaseCollector):
    """Collects 13F-HR filings and surfaces new / significantly changed hedge fund positions."""

    name = "sec_13f"
    _rate_limit_delay = 0.15

    # ── public ──────────────────────────────────────────────────────────────

    def collect(self) -> list[RawEvent]:
        global _ticker_map, _ticker_map_loaded
        if not _ticker_map_loaded:
            self._load_ticker_map()

        seen = self._seen_accessions()
        events: list[RawEvent] = []

        resp = self._get(_ATOM_13F_URL)
        root = ET.fromstring(resp.text)

        for entry in root.findall(f"{{{_ATOM_NS}}}entry"):
            accession = self._accession_from_entry(entry)
            if not accession or accession in seen:
                continue

            filing_href = entry.findtext(f"{{{_EDGAR_NS}}}filing-href") or ""
            fund_name = (entry.findtext(f"{{{_EDGAR_NS}}}company-name") or "").strip()
            filed_date = entry.findtext(f"{{{_EDGAR_NS}}}filing-date")

            try:
                new = self._process_13f(accession, filing_href, fund_name, filed_date)
                events.extend(new)
            except Exception as exc:
                self.logger.warning("Skipping 13F %s (%s): %s", accession, fund_name, exc)

        self.logger.info("Collected %d new 13F event(s)", len(events))
        return events

    # ── ticker map ───────────────────────────────────────────────────────────

    def _load_ticker_map(self) -> None:
        global _ticker_map, _ticker_map_loaded
        try:
            resp = self._get(_TICKER_MAP_URL)
            result: dict[str, str] = {}
            for rec in resp.json().values():
                ticker = str(rec.get("ticker") or "").strip().upper()
                title  = str(rec.get("title")  or "").strip()
                if ticker and title:
                    key = _norm_name(title)
                    if key:
                        result[key] = ticker
            _ticker_map = result
            self.logger.info("Loaded %d company name→ticker mappings", len(result))
        except Exception as exc:
            self.logger.warning("Failed to load company tickers map: %s", exc)
        finally:
            _ticker_map_loaded = True

    def _resolve_ticker(self, issuer_name: str) -> str | None:
        norm = _norm_name(issuer_name)
        if not norm:
            return None
        if norm in _ticker_map:
            return _ticker_map[norm]
        # Try progressively shorter prefix — handles trailing extra descriptor words
        words = re.findall(r"[A-Z0-9]+", norm)
        for length in range(len(words) - 1, 0, -1):
            partial = "".join(words[:length])
            if partial in _ticker_map:
                return _ticker_map[partial]
        return None

    # ── filing pipeline ──────────────────────────────────────────────────────

    def _seen_accessions(self) -> set[str]:
        with open_db() as conn:
            rows = conn.execute(
                "SELECT json_extract(metadata, '$.accession_number') "
                "FROM raw_events WHERE source = ?",
                (EventSource.SEC_13F.value,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def _accession_from_entry(self, entry) -> str | None:
        id_text = entry.findtext(f"{{{_ATOM_NS}}}id") or ""
        m = re.search(r"accession-number=([\d\-]+)", id_text)
        return m.group(1) if m else None

    def _parse_href(self, href: str) -> tuple[str, str]:
        m = re.search(r"/Archives/edgar/data/(\d+)/([\d\-]+)/", href)
        return (m.group(1), m.group(2)) if m else ("", "")

    def _process_13f(
        self, accession: str, filing_href: str, fund_name: str, filed_date_str: str | None
    ) -> list[RawEvent]:
        cik, acc_dashes = self._parse_href(filing_href)
        if not cik:
            return []

        info_file = self._find_info_table(cik, acc_dashes)
        if not info_file:
            self.logger.debug("No info table XML found in 13F %s", accession)
            return []

        acc_nodash = acc_dashes.replace("-", "")
        xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{info_file}"
        resp = self._get(xml_url)

        filed_at = _parse_dt(filed_date_str) or datetime.utcnow()
        return self._parse_info_table(resp.text, accession, fund_name, cik, filed_at)

    def _find_info_table(self, cik: str, acc_dashes: str) -> str | None:
        """Locate the information table XML in the filing's index."""
        acc_nodash = acc_dashes.replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/index.json"
        try:
            items = self._get(url).json().get("directory", {}).get("item", [])
            # Prefer file with "infotable" in its name
            for item in items:
                name = item.get("name", "")
                if "infotable" in name.lower() and name.endswith(".xml"):
                    return name
            # Fallback: largest 13F-HR XML (the cover page is usually the smaller one)
            candidates = [
                i for i in items
                if i.get("type") == "13F-HR" and i.get("name", "").endswith(".xml")
            ]
            if candidates:
                return max(candidates, key=lambda x: int(x.get("size") or 0))["name"]
        except Exception as exc:
            self.logger.debug("index.json failed for 13F %s/%s: %s", cik, acc_dashes, exc)
        return None

    # ── XML parsing ──────────────────────────────────────────────────────────

    def _parse_info_table(
        self, xml_text: str, accession: str, fund_name: str, fund_cik: str, filed_at: datetime
    ) -> list[RawEvent]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            self.logger.warning("XML parse error in 13F %s: %s", accession, exc)
            return []

        # Handle both namespaced and non-namespaced information tables
        entries = root.findall(_it("infoTable")) or root.findall("infoTable")
        if not entries:
            return []

        events: list[RawEvent] = []
        to_save: list[dict] = []

        for entry in entries:
            result = self._process_holding(entry, accession, fund_name, fund_cik, filed_at)
            if result is None:
                continue
            ticker, shares, value_usd, event = result
            to_save.append({
                "fund_name": fund_name, "fund_cik": fund_cik,
                "ticker": ticker, "shares": shares, "value_usd": value_usd,
                "filed_at": filed_at.isoformat(), "accession_number": accession,
            })
            if event:
                events.append(event)

        if to_save:
            self._save_holdings(to_save)

        self.logger.debug(
            "13F %s (%s): %d holdings stored, %d events generated",
            accession, fund_name, len(to_save), len(events),
        )
        return events

    def _process_holding(
        self, entry, accession: str, fund_name: str, fund_cik: str, filed_at: datetime
    ) -> tuple[str, float, float, RawEvent | None] | None:
        """Parse one <infoTable> entry. Returns (ticker, shares, value_usd, event|None)."""

        # Skip options/derivatives (putCall = "Put" or "Call")
        put_call = (
            entry.findtext(_it("putCall")) or entry.findtext("putCall") or ""
        ).strip().lower()
        if put_call in ("put", "call"):
            return None

        # Skip non-equity instruments (bonds, etc. have sshPrnamtType = "PRN")
        prn_type = (
            entry.findtext(f"{_it('shrsOrPrnAmt')}/{_it('sshPrnamtType')}")
            or entry.findtext("shrsOrPrnAmt/sshPrnamtType")
            or "SH"
        ).strip().upper()
        if prn_type != "SH":
            return None

        issuer = (
            entry.findtext(_it("nameOfIssuer")) or entry.findtext("nameOfIssuer") or ""
        ).strip()

        ticker = self._resolve_ticker(issuer)
        if not ticker:
            return None

        try:
            # 13F value is in $thousands
            val_raw = (
                entry.findtext(_it("value")) or entry.findtext("value") or "0"
            ).replace(",", "")
            value_usd = float(val_raw) * 1000

            shares_raw = (
                entry.findtext(f"{_it('shrsOrPrnAmt')}/{_it('sshPrnamt')}")
                or entry.findtext("shrsOrPrnAmt/sshPrnamt")
                or "0"
            ).replace(",", "")
            shares = float(shares_raw)
        except ValueError:
            return None

        if value_usd < _MIN_HOLDING_USD:
            return None

        # ── determine direction from change vs prior holding ─────────────────
        prior = self._get_prior_shares(fund_name, ticker)
        event: RawEvent | None = None

        if prior is None:
            # First time we've ever seen this fund hold this ticker
            if value_usd >= _NEW_POSITION_MIN_USD:
                event = self._make_event(
                    ticker, TradeDirection.BUY, value_usd, shares, 100.0,
                    issuer, fund_name, fund_cik, accession, filed_at,
                )
        else:
            pct = ((shares - prior) / prior * 100) if prior > 0 else 100.0
            if pct >= _CHANGE_THRESHOLD_PCT:
                event = self._make_event(
                    ticker, TradeDirection.BUY, value_usd, shares, pct,
                    issuer, fund_name, fund_cik, accession, filed_at,
                )
            elif pct <= -_CHANGE_THRESHOLD_PCT:
                event = self._make_event(
                    ticker, TradeDirection.SELL, value_usd, shares, pct,
                    issuer, fund_name, fund_cik, accession, filed_at,
                )
            # else: stable position — saved but no event

        return ticker, shares, value_usd, event

    def _make_event(
        self,
        ticker: str,
        direction: TradeDirection,
        value_usd: float,
        shares: float,
        pct_change: float,
        issuer: str,
        fund_name: str,
        fund_cik: str,
        accession: str,
        filed_at: datetime,
    ) -> RawEvent:
        return RawEvent(
            source=EventSource.SEC_13F,
            ticker=ticker,
            direction=direction,
            amount_usd=value_usd,
            actor=fund_name,
            actor_role="Hedge Fund",
            filed_at=filed_at,
            metadata={
                "accession_number": accession,
                "fund_cik":         fund_cik,
                "issuer_name":      issuer,
                "shares":           shares,
                "value_usd":        value_usd,
                "pct_change":       round(pct_change, 1),
            },
        )

    # ── DB helpers ───────────────────────────────────────────────────────────

    def _get_prior_shares(self, fund_name: str, ticker: str) -> float | None:
        """Most recent stored share count for this fund+ticker. None = never seen."""
        with open_db() as conn:
            row = conn.execute(
                """SELECT shares FROM hedge_holdings
                   WHERE fund_name = ? AND ticker = ?
                   ORDER BY filed_at DESC LIMIT 1""",
                (fund_name, ticker),
            ).fetchone()
        return float(row["shares"]) if row else None

    def _save_holdings(self, holdings: list[dict]) -> None:
        with open_db() as conn:
            conn.executemany(
                """INSERT OR IGNORE INTO hedge_holdings
                   (fund_name, fund_cik, ticker, shares, value_usd, filed_at, accession_number)
                   VALUES (:fund_name, :fund_cik, :ticker, :shares, :value_usd,
                           :filed_at, :accession_number)""",
                holdings,
            )
