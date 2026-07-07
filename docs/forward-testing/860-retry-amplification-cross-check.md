# #860 — Retry-amplification failure class + executor-layer cross-check

**Date:** 2026-07-07  
**Scope:** child of epic #826; doctrine hardening only  
**Runtime posture:** audit/documentation change; **no live-executor behavior change**

## Epic #826 remediation-scope addition

Add **retry amplification** as a named failure class in the #826 remediation scope:

> Retry amplification is the failure mode where an agent/executor receives an invalid or degraded order response, generates a slightly different request, retries, receives another invalid response, and repeats until the loop consumes broker/API quota or compounds live-risk exposure. Ralph's executor policy is: **bounded retries + backoff + circuit-break/page on repeated invalid submissions; no retry loop may mutate-and-resubmit unbounded.**

This class complements the existing #826 money-path findings: it is not about a single bad order; it is about the control loop around repeated broker rejection or degraded external-service responses.

## Propose / validate / approve / enforce split

The Meta production-agent doctrine maps cleanly onto Ralph's live executor path:

| Layer | Ralph location | Responsibility | #860 guardrail implication |
|---|---|---|---|
| **Propose** | `generate_signal()` → `to_dispatch` → `_dispatch_collected()` in `engine/src/live/executor.py` | Strategy code proposes a Buy/Sell signal. | Proposal code must not talk to the broker directly. |
| **Validate** | Session/risk/news/live-only gates before `_send_order_now()`; CrossTrade order-format eligibility inside `_send_order_now()` | Check that an entry is legal and representable before it reaches the broker. | Invalid proposals should be suppressed before broker submission where possible. |
| **Approve** | Runtime state gates: failure pauses, live-only cooldown/max-entries, FT/promotion invariants from #492 before seats become tradeable | Decide whether a valid proposal is allowed in current live context. | Repeated rejections should flip approval to “pause/circuit,” not keep re-approving. |
| **Enforce** | `_send_order_now()` → `_execute_crosstrade()` → `CrossTradeTrader.place_*()` → `CrossTradeClient.send_webhook()` | Emit the actual CrossTrade/NinjaTrader command and verify/reconcile outcomes. | Enforcement retries must be bounded and non-mutating unless an explicit safety action is intended. |

#492 / `invariant_enforced` is primarily an **approval-layer** cutover: it determines which seats may become live+enabled. It does not replace order-path validation or broker enforcement guards; it ensures the executor only sees seats that passed the verification pipeline once the cutover is armed.

## Existing retry-site audit

Read-only audit of the executor/CrossTrade order-path retry surfaces:

| Site | Current behavior | Retry-amplification verdict |
|---|---|---|
| `CrossTradeClient._request()` (`engine/src/crosstrade/client.py:93`) | REST calls retry at most `max_retries=3`; `429` honors `Retry-After`; `5xx` and connection errors use exponential backoff. | **Bounded.** This covers REST reads/writes, not webhook order submission. Keep `max_retries` finite. |
| `CrossTradeClient.send_webhook()` (`engine/src/crosstrade/client.py:198`) | CrossTrade webhook submission is one-shot. It returns/raises once; no client-level retry loop. | **No amplification loop.** A webhook failure becomes caller-visible rejection/error. |
| `CrossTradeTrader.place_bracket()` and sibling send methods (`engine/src/crosstrade/trading.py:184`, `:227`, `:349`, `:369`, `:446`, `:489`) | Build semicolon-delimited signal and call `send_webhook()` once. Error responses become `Rejected` results. | **No mutate-and-resubmit.** Order payload is not rewritten and retried. |
| `_send_order_now()` rejection path (`engine/src/live/executor.py:3229`, rejection logs at `:3393`, pause at `:3407`) | On `Rejected`, increments consecutive failures; after 3 failures, pauses the strategy for 30 minutes plus recovery cooldown. | **Circuit-break exists.** Repeated invalid entries stop being approved. |
| `_try_save_bracket_order_ids()` (`engine/src/live/executor.py:8546`) | Reads `/orders` up to 3 times with 500ms sleeps to capture protective TP/SL IDs after a fill. | **Bounded read retry.** It does not submit or mutate broker orders. |
| `_fast_poll_after_send()` (`engine/src/live/executor.py:8808`) | Polls DB/CrossTrade positions after a send to detect fills; if booking fails, re-adds pending for bookkeeping retry. | **Not order resubmission.** It retries state booking/detection, not broker placement. |
| `_flatten_with_verify()` (`engine/src/live/executor.py:6073`) | Sends `closeposition`, sleeps, verifies `/positions`, repeats up to 3 attempts. | **Bounded enforcement retry.** Repeated close commands are intentional safety enforcement, not mutated invalid entries. |
| `_orphan_retry_due()` (`engine/src/live/executor.py:7188`) + post-session sweep | Quarantined orphan flatten retries back off: 60s, 5m, 15m, 1h, then hourly. | **Backoff exists.** Persistent failures do not hammer every executor tick. |
| Post-session flatten failure counter (`engine/src/live/executor.py:9633`) | Failed post-session flatten keeps the order pending and pages after repeated failures. | **Circuit/page exists.** The loop stays loud and bounded by alerting/backstops. |

## Findings filed as evidence on #860

1. No current CrossTrade webhook order-placement path mutates and resubmits an invalid order unbounded.
2. Entry rejection already has a strategy-level circuit breaker after 3 consecutive failures.
3. REST retries are bounded and use backoff/rate-limit waits.
4. Flatten retries are the highest-risk repeat-enforcement surface, but they are bounded and paired with verification, quarantine/backoff, and operator alerting.
5. The doctrine should remain explicit because future “smart retry” changes are exactly where retry amplification could enter.

## Future-change guardrail

Any future change that adds retry behavior around order submission must satisfy all four constraints before merge:

- retry count is finite and visible in code;
- retry cadence has backoff or rate-limit respect;
- invalid/rejected responses circuit-break instead of mutating and resubmitting indefinitely;
- repeated failure produces an operator-visible alert or quarantine state.

## Anti-scope

This issue intentionally does **not** change `engine/src/live/`, CrossTrade execution, live strategy rows, production services, or runtime flags. It records the named failure class and verifies the current order path against it without touching the money path.
