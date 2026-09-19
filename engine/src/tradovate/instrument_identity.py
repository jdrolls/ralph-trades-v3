"""Pure IBKR feed identity mapping shared by execution and audit code.

Keep this module dependency-light: post-market audit needs the exact same
identity resolution as the executor, but must not require the IBKR client just
to import its evidence reader.
"""

# Ralph instrument ID -> IBKR (symbol, exchange) mapping.
INSTRUMENT_MAP: dict[str, tuple[str, str]] = {
    # Index futures
    "ES.v.0": ("ES", "CME"),
    "NQ.v.0": ("NQ", "CME"),
    "YM.v.0": ("YM", "CBOT"),
    "RTY.v.0": ("RTY", "CME"),
    # Energy
    "CL.v.0": ("CL", "NYMEX"),
    "NG.v.0": ("NG", "NYMEX"),
    "QM.v.0": ("QM", "NYMEX"),
    # Metals (suspended on Apex but kept for backtesting)
    "GC.v.0": ("GC", "COMEX"),
    "SI.v.0": ("SI", "COMEX"),
    "PL.v.0": ("PL", "NYMEX"),
    "HG.v.0": ("HG", "COMEX"),
    # Bonds / Rates
    "ZN.v.0": ("ZN", "CBOT"),
    "ZB.v.0": ("ZB", "CBOT"),
    "ZF.v.0": ("ZF", "CBOT"),
    "ZT.v.0": ("ZT", "CBOT"),
    "UB.v.0": ("UB", "CBOT"),
    # Agriculture
    "ZC.v.0": ("ZC", "CBOT"),
    "ZS.v.0": ("ZS", "CBOT"),
    # Currencies — IBKR uses 3-letter ISO codes, not CME 6-letter codes
    "6E.v.0": ("EUR", "CME"),
    "6J.v.0": ("JPY", "CME"),
    "6B": ("GBP", "CME"),
    "6C.v.0": ("CAD", "CME"),
    "6A.v.0": ("AUD", "CME"),
    "6S": ("CHF", "CME"),
    # Mini / Micro instruments
    "MES.v.0": ("MES", "CME"),
    "MNQ.v.0": ("MNQ", "CME"),
    "MYM.v.0": ("MYM", "CBOT"),
    "M2K.v.0": ("M2K", "CME"),
    "MGC.v.0": ("MGC", "COMEX"),
    "MCL.v.0": ("MCL", "NYMEX"),
    "SIL.v.0": ("SIL", "COMEX"),
    "MNG.v.0": ("MNG", "NYMEX"),
    "M6E.v.0": ("M6E", "CME"),
    "M6A.v.0": ("M6A", "CME"),
}


def canonical_ibkr_instrument_id(instrument_id: str) -> str:
    """Resolve a Ralph ID to a supported IBKR feed key without masking unknowns."""
    if instrument_id in INSTRUMENT_MAP:
        return instrument_id

    continuous_candidate = f"{instrument_id}.v.0"
    if continuous_candidate in INSTRUMENT_MAP:
        return continuous_candidate

    return instrument_id
