# Verifying dashboard changes against real VPS data

Notes for verifying frontend changes that consume `/api/*` endpoints, when production data lives on the VPS (`ssh ralph-live`) and local Postgres is stale (12-table dev instance, see `feedback_local_db_is_stale_use_vps.md`).

> **Updated:** 2026-04-27

---

## The trap: full E2E through SSH tunnel doesn't work

The natural instinct — run `bun run dev` locally, `ssh -L 4000:localhost:4000 ralph-live` to point the dashboard at the real API, navigate via Browser, click around — fails. Pages hang on "Loading..." indefinitely:

- The runs table is 46 GB and the engine holds load average 5–6 most of the time.
- Postgres `statement_timeout` is 10 s; many `/api/stats*` and `/api/learning/*` queries already brush against it under engine load.
- Dashboard pages fan out to **multiple** slow endpoints on mount (`/explorer/[id]` hits winners + runs + score-history + categories + …). Even one slow endpoint blocks the spinner; through a tunnel, two or three guarantees a hang.
- The middleware Basic-auth interferes too: navigating with `http://:password@host` puts credentials in the document URL, and `fetch()` from that origin then refuses with `Request cannot be constructed from a URL that includes credentials`.

Hit this 2026-04-27 verifying issue #41 (diversification check). All three of `/explorer/[id]`, `/leaderboard`, `/live` hung on first paint.

---

## The render-proof technique (use this instead)

Curl the endpoint via the dashboard proxy, write a small static HTML that renders the response, screenshot it. This proves end-to-end data flow (auth → proxy → tunnel → API → Postgres → JSON) **and** the visual structure of the output, without paying the page-fanout tax.

### Step 1 — prove the data path

```bash
# Forward the API to localhost (background, persists for the session)
ssh -L 4000:localhost:4000 -N -f ralph-live

# Start the dashboard with auth disabled-by-trivial-password
cd dashboard && RALPH_SITE_PASSWORD=test-local bun run dev &

# Curl the new endpoint through the dashboard proxy
curl -s -u ":test-local" \
  "http://localhost:3000/api/your/endpoint?winner_id=...&account_id=4" | jq .
```

If the JSON looks right here, the data path works. The middleware, the proxy rewrite, the tunnel, and the API are all proven.

### Step 2 — render the response visually

Generate a static HTML file that consumes the real JSON and produces the same DOM your React component emits (inline CSS approximating the Tailwind classes is fine). Write to `/tmp/render-proof.html`. Capture it with the Browser skill:

```bash
bun run ~/.claude/skills/Browser/Tools/Browse.ts navigate "file:///tmp/render-proof.html"
bun run ~/.claude/skills/Browser/Tools/Browse.ts screenshot /tmp/render-proof.png
```

Inspect the screenshot. Verify the elements your test plan asks for — badges, lists, warnings, etc. Compare structurally against the React component's JSX.

### Step 3 — what this proves vs. what it doesn't

**Proves:**
- The endpoint returns the right shape against real production data.
- The auth, proxy, tunnel, and database query path all work end-to-end.
- The response data, rendered into the same DOM structure, looks right visually.

**Doesn't prove:**
- That the React component code itself runs without runtime errors. (TypeScript check covers this — the component is type-safe against the response shape.)
- That Tailwind classes resolve identically to the inline CSS approximation.
- That the actual modal mounts and unmounts cleanly in the parent page.

For the runtime + Tailwind concerns, run the typecheck and rely on the post-merge VPS deploy + a real `ralph.rhds.dev` smoke test as the final gate. The render-proof closes the gap fast enough to get to merge.

---

## When you don't need this at all

If the change is **read-only and structural** (adding a doc entry, fixing a type, renaming a prop), TypeScript + the existing build is enough — skip the verification dance entirely.

The render-proof is for the case where you've added a real API endpoint or a UI surface and need to validate the wiring against production data **before** the post-merge deploy makes it visible on `ralph.rhds.dev`.

---

## See also

- [`GIT_WORKFLOW.md`](GIT_WORKFLOW.md) — parallel-agent worktree rules
- [`RUNBOOK.md`](RUNBOOK.md) — VPS deploy procedures
- `~/.claude/projects/-Users-jdrolls-live-ralph-trades-v3/memory/feedback_dashboard_pages_hang_through_ssh_tunnel.md` — auto-memory entry covering the same constraint
