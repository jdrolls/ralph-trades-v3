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

# Monthly contracts: all months
MONTHLY_MONTHS = list(range(1, 13))

# Which instruments use quarterly vs monthly expiration
QUARTERLY_INSTRUMENTS = {
    "ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K",
    "6E", "6J", "6B", "6A", "6C", "6S", "M6E",
    "ZN", "ZB", "ZF", "ZT",
    "ZC", "ZS", "ZW", "ZM", "ZL",
}

# Monthly instruments
MONTHLY_INSTRUMENTS = {
    "GC", "MGC", "SI", "SIL", "HG",
    "CL", "MCL", "NG", "MNG",
    "MBT", "MET",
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

    now = reference_date or datetime.utcnow()
    year = now.year
    month = now.month

    if base_symbol in QUARTERLY_INSTRUMENTS:
        months = QUARTERLY_MONTHS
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
                "contract_not_found",
                symbol=symbol,
                base=base_symbol,
            )
            # Try without the year digit (some symbols differ)
            return {}

        log.debug(
            "active_contract",
            base=base_symbol,
            contract=symbol,
            contract_id=contract.get("id"),
        )
        return contract

    async def get_contract_id(self, base_symbol: str) -> Optional[int]:
        """Get the Tradovate contract ID for the front-month contract."""
        contract = await self.get_active_contract(base_symbol)
        return contract.get("id")

    def clear_cache(self) -> None:
        """Clear the contract cache (call on rollover)."""
        self._contract_cache.clear()
