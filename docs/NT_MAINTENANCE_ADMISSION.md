# Manual maintenance admission contract

The maintenance migration adds database writes by entry producers. Deployment
requires independent money-path and security review of every producer integration.
Installing this schema alone establishes no global entry containment; unregistered
entry paths, the desktop, third-party senders, and previously accepted asynchronous
entries still require coverage and independent evidence. No deployment trigger or
unattended recovery activation is added here.

Each producer connection must authenticate as the exact role registered for its
host and producer ID. Membership in the broad producer capability is insufficient.
Provision dedicated producer identities with NOINHERIT and narrowly grant the
acquire/finish functions to those identities; do not share credentials between
independent producers. Both acquisition and finishing bind host, producer ID and
session_user. A role registered for multiple hosts is authorized for those hosts.

The producer finish API is `(connection, host, producer_id, dispatch_id, outcome)`.
Only `rejected` is accepted, and the provider may use it only for a definitive
rejection before dispatch. HTTP success, Sent/accepted acknowledgements, timeouts,
transport exceptions and ambiguous broker responses leave the admission open.
Confirmed execution, cancellation or exit must be resolved by the independent
evidence reconciler using authoritative evidence. An HTTP acknowledgement does
not prove an asynchronous NinjaTrader entry has become observable or terminal.

A requested hold immediately denies further registered entry admissions. It has
no expiry or automatic cancellation. Outstanding unknown admissions keep it
requested indefinitely, including after process failure. A trusted reconciler
must establish their outcome; time elapsed is not evidence. The owner can then
activate after drain and explicitly release only against fresh independently
published readiness. Exits, cancellation and monitoring remain outside this entry
gate. There is currently no separate abandoned-request cancellation routine.

Readiness evidence IDs identify immutable observations. Repeating an ID returns
false and never refreshes its timestamp. When an observation expires, the
reconciler must collect new evidence and publish a new unique ID. Readiness is
accepted up to five minutes old but release requires an observation within ten
seconds, with no future timestamp. The adapter requires timezone-aware datetimes
and converts them to UTC. Stock psycopg2 UUID strings are normalized locally;
callers need no global UUID typecaster.

Run the disposable PostgreSQL 16 tests with:

```
python3 -m pytest scripts/__tests__/test_nt_maintenance_admission.py -q
```

Docker or PostgreSQL startup failure fails this suite; it does not skip validation.
