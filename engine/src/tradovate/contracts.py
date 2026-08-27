"""
Tradovate Contract Utilities

Handles instrument/contract lookup and automatic front-month rollover.
Tradovate uses contract IDs (integers) for orders; symbols for market data.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from src.tradovate.client import TradovateClient

log = logging.getLogger(__name__)

# CME contract month codes
MONTH_CODES = {
    1: "F",
    2: "G",
    3: "H",
    4: "J",
    5: "K",
    6: "M",
    7: "N",
    8: "Q",
    9: "U",
    10: "V",
    11: "X",
    12: "Z",
}

# Quarterly contracts (most futures): H, M, U, Z
QUARTERLY_MONTHS = [3, 6, 9, 12]

# Bi-monthly (even months): Gold, Silver active months — G, J, M, Q, V, Z
BIMONTHLY_MONTHS = [2, 4, 6, 8, 10, 12]

# Monthly contracts: all months
MONTHLY_MONTHS = list(range(1, 13))

# Which instruments use quarterly vs monthly expiration
QUARTERLY_INSTRUMENTS = {
    # Equity indices (CME): Mar/Jun/Sep/Dec
    "ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K",
    # Currencies (CME): Mar/Jun/Sep/Dec
    "6E", "6J", "6B", "6A", "6C", "6S", "M6E", "M6A",
    # Interest rates/bonds (CBOT): Mar/Jun/Sep/Dec
    "ZN", "ZB", "ZF", "ZT", "UB",
    # SOFR (CME): Mar/Jun/Sep/Dec
    "SR3",
    # Corn fallback cadence: Mar/Jun/Sep/Dec
    "ZC",
    # Palladium (NYMEX): Mar/Jun/Sep/Dec
    "PA",
}

# Bi-monthly instruments (even months active — Feb/Apr/Jun/Aug/Oct/Dec)
# Gold and Silver concentrate volume on even months; odd months are illiquid
BIMONTHLY_INSTRUMENTS = {
    "GC", "MGC",  # Gold
    "SI", "SIL",  # Silver
}

# Monthly instruments (all 12 calendar months active)
MONTHLY_INSTRUMENTS = {
    "HG",         # Copper
    "PL",         # Platinum (front 3 consecutive + Jan/Apr/Jul/Oct quarterly)
    # Energy (NYMEX): all months
    "CL", "MCL",  # Crude Oil (WTI)
    "QM",         # Mini Crude Oil (same cycle as CL)
    "NG", "MNG",  # Natural Gas
}

# Instruments known to have limited or no data in Tradovate's DEMO environment.
# These require a live (non-demo) Tradovate account for market data.
# Attempting to use these in demo will result in no_bars_returned from getchart.
DEMO_DATA_LIMITED = {
    "PL",   # Platinum — NYMEX, not reliably available in Tradovate demo
    "PA",   # Palladium — NYMEX, not reliably available in Tradovate demo
    "QM",   # Mini Crude Oil — may have limited demo data
}


def get_front_month_symbol(
    base_symbol: str,
    reference_date: Optional[datetime] = None,
    roll_days_before: int = 2,
) -> str:
    """Generate the front-month contract symbol for Tradovate.

    Args:
        base_symbol: Root symbol like 'ES', 'NQ', 'GC'
        reference_date: Date to calculate from (default: now)
        roll_days_before: Days before expiry month to roll

    Returns:
        Full contract symbol like 'ESH6' (ES March 2026)
    """
    # Strip .v.0 suffix from legacy instrument IDs (e.g., 'RTY.v.0' → 'RTY')
    base_symbol = base_symbol.replace('.v.0', '')

    if base_symbol in DEMO_DATA_LIMITED:
        log.warning(
            "demo_data_limited: symbol=%s — this instrument may have no market data "
            "in the Tradovate demo environment. A live account may be required.",
            base_symbol,
        )

    now = reference_date or datetime.utcnow()
    year = now.year
    month = now.month

    if base_symbol == "ZS":
        # Soybeans are physically delivered. CrossTrade owns the production
        # pre-delivery rule, so fallback must resolve the identical contract
        # instead of retaining the generic delivery-month-through-day-13 rule.
        from src.crosstrade.trading import _get_front_month_mmyy

        delivery_month, delivery_year = map(
            int, _get_front_month_mmyy(base_symbol, ref_date=now).split("-")
        )
        return f"{base_symbol}{MONTH_CODES[delivery_month]}{delivery_year % 10}"

    if base_symbol in QUARTERLY_INSTRUMENTS:
        months = QUARTERLY_MONTHS
    elif base_symbol in BIMONTHLY_INSTRUMENTS:
        months = BIMONTHLY_MONTHS
    elif base_symbol in MONTHLY_INSTRUMENTS:
        months = MONTHLY_MONTHS
    else:
        # Default to quarterly
        months = QUARTERLY_MONTHS

    # Find the current or next contract month
    contract_month = None
    contract_year = year

    for m in months:
        if m > month or (m == month and now.day <= 15 - roll_days_before):
            contract_month = m
            break

    if contract_month is None:
        # Roll to first month of next cycle
        contract_month = months[0]
        contract_year = year + 1

    month_code = MONTH_CODES[contract_month]
    year_digit = contract_year % 10

    return f"{base_symbol}{month_code}{year_digit}"


class ContractManager:
    """Manages contract lookup and rollover via Tradovate API."""

    def __init__(self, client: TradovateClient):
        self.client = client
        self._contract_cache: dict[str, dict] = {}

    async def find_contract(self, symbol: str) -> dict:
        """Find a contract by its full symbol (e.g., 'ESH6').

        Returns contract dict with id, name, contractMaturityId, etc.
        """
        if symbol in self._contract_cache:
            return self._contract_cache[symbol]

        result = await self.client.find_contract(symbol)
        if result:
            self._contract_cache[symbol] = result
        return result

    async def get_active_contract(
        self, base_symbol: str, reference_date: Optional[datetime] = None
    ) -> dict:
        """Get the currently active (front-month) contract for an instrument.

        Handles automatic rollover: if within 2 days of expiration,
        returns the next contract.
        """
        symbol = get_front_month_symbol(base_symbol, reference_date)
        contract = await self.find_contract(symbol)

        if not contract:
            log.warning(
                "contract_not_found: symbol=%s base=%s",
                symbol, base_symbol,
            )
            # Try without the year digit (some symbols differ)
            return {}

        log.debug(
            "active_contract: base=%s contract=%s contract_id=%s",
            base_symbol, symbol, contract.get("id"),
        )
        return contract

    async def get_contract_id(self, base_symbol: str) -> Optional[int]:
        """Get the Tradovate contract ID for the front-month contract."""
        contract = await self.get_active_contract(base_symbol)
        return contract.get("id")

    async def get_contract_id_and_symbol(self, base_symbol: str) -> tuple[Optional[int], Optional[str]]:
        """Get both the Tradovate contract ID and symbol for the front-month contract."""
        contract = await self.get_active_contract(base_symbol)
        return contract.get("id"), contract.get("name")

    def clear_cache(self) -> None:
        """Clear the contract cache (call on rollover)."""
        self._contract_cache.clear()
