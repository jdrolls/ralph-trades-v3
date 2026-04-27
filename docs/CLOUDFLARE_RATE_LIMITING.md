# Cloudflare Rate Limiting & Bot Protection — `ralph.rhds.dev`

**Status:** Recommended configuration (Cloudflare dashboard, no code change)
**Resolves:** [#28](https://github.com/jdrolls/ralph-trades-v3/issues/28) — No rate-limit / brute-force protection on Basic auth
**Related:** [#18](https://github.com/jdrolls/ralph-trades-v3/issues/18) (Next CVE patch), [#19](https://github.com/jdrolls/ralph-trades-v3/issues/19) (CF Access JWT)

## Why this lives in Cloudflare, not code

The dashboard sits behind `cloudflared` → Cloudflare edge → origin. Rate limiting at the edge:

- Blocks abuse before it reaches the Next.js middleware.
- Survives dashboard restarts (no in-memory counter to reset).
- Doesn't bloat the bundle or add a Redis dependency.

Once #19's CF Access JWT path is fully enforced (`CF_ACCESS_ENABLED=true` in dashboard env), Basic auth becomes a fallback only — but the rate limit still protects the host against credential-stuffing on the residual Basic-auth path and against scraping of unauthenticated 401 responses.

## Configuration

### 1. Rate Limiting Rule

**Cloudflare dashboard → `rhds.dev` zone → Security → WAF → Rate limiting rules → Create rule**

| Field | Value |
|---|---|
| Rule name | `ralph-rhds-dev-basic-auth-throttle` |
| If incoming requests match | Custom filter expression |
| Expression | `(http.host eq "ralph.rhds.dev") and not (http.request.uri.path matches "^/_next/(static\|image)") and not (http.request.uri.path eq "/favicon.ico")` |
| Characteristics | IP source address |
| Period | 1 minute |
| Requests | 30 |
| Action | Block |
| Duration | 10 minutes |
| Response | Default (429) |

Notes:
- Excluding `_next/static` and `_next/image` keeps page navigation fast — these are CDN-cached assets that fan out per-page.
- 30 req/min/IP is well above human navigation but throttles password-grinding to ~43k attempts/day/IP — slow enough that a weak-but-non-default password survives long enough to rotate.
- 10-minute block escalates the penalty so retry loops don't immediately resume.

### 2. Bot Fight Mode

**Cloudflare dashboard → `rhds.dev` zone → Security → Bots → Bot Fight Mode → On**

Free-tier feature. Challenges traffic Cloudflare classifies as automated (`cf.client.bot` true). Won't block legitimate browsers; will challenge headless scrapers and most botnets.

If false positives appear (e.g., the dashboard itself fetches via fetch/XHR and gets challenged), upgrade to Super Bot Fight Mode and exempt likely-automated paths via a Skip rule.

### 3. Verification

After deploying both rules, from a non-allowlisted IP:

```bash
# Should succeed up to ~30 req/min, then start returning 429
for i in {1..40}; do
  curl -s -o /dev/null -w "%{http_code}\n" https://ralph.rhds.dev/ -u "wrong:wrong"
done
```

Expected: ~30 × `401`, then `429`s. After 10 min the block lifts.

Also confirm `cf-mitigated` header now appears on blocked requests:

```bash
curl -sI https://ralph.rhds.dev/ -u "wrong:wrong" | grep -i cf-mitigated
```

## Why not in-app rate limiting?

A code-side rate limiter in `dashboard/src/middleware.ts` was considered (Path B in the issue triage) and rejected:

- Edge runtime middleware can't share state across regions — every PoP gets its own counter, defeating the throttle.
- Adding KV or Durable Objects for shared state means a real deploy + spend on a problem CF Rate Limiting solves natively.
- An in-memory Map per Lambda instance is essentially decorative.

## Relationship to #18 (CF Access)

When `CF_ACCESS_ENABLED=true`:

- `middleware.ts` requires a verified `cf-access-jwt-assertion` header — Basic auth is **not** a fallback.
- Brute-forcing the dashboard now means brute-forcing CF Access (Google SSO + email allowlist), which is rate-limited and identity-bound by Cloudflare.
- This rule still applies — it protects against scraping, DoS at the host level, and any temporary Basic-auth windows during CF Access misconfiguration.
