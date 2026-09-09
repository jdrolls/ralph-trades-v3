# Attended scoped copier discovery

`collect_scoped_copier_discovery.py` is a recorded, read-only diagnostic for
the selected Apex copier tab. It is intentionally separate from the passive
collector. The caller must already hold the reviewed console lease and supply
the exact NinjaTrader PID, session, raw process start ticks, and verified root
HWND.

The collector raises only that root HWND with `SetForegroundWindow`, then
starts the fixed PowerShell child with `CREATE_NO_WINDOW`. The child checks the
same PID/start identity, finds exactly one selected tab whose class is
`ApexCopierTab`, and bounds traversal to its `ScrollViewer` row subtree. It
does not click, invoke, toggle, select, scroll, or change any copier value.
Unknown UI names and values are per-capture HMAC tokens. Safe class and
automation identifiers are retained only when they match the restricted
identifier grammar. Only exact public `ON`/`OFF` labels may be emitted as
state; missing or unsupported state remains null.

The signed recording is scoped and explicitly has
`authoritative_topology=false` and `complete=false`. It cannot authorize a
copier write, unlatch an exclusion, or establish that an account is safe to
trade. A post-action identity and recorder-custody check is required before
the evidence is accepted.
