# DeepSeek Web userToken: expiry, rotation, and revocation

Research date: 2026-12-06. Question: why do DeepSeek Web tokens keep dying
under 9Router gateway use, and is the Playwright-vs-real-Chrome browser
the cause?

## Two-token architecture (how the ecosystem uses deepseek-web)

- The browser `localStorage["userToken"]` is a **refresh-style credential**,
  not the chat token itself. Clients exchange it via
  `GET /api/v0/users/current` for a short-lived access token
  (`biz_data.token`), cache that access token (~3600s TTL), and use it with
  a per-request PoW challenge for completions. DeepSeek allows one active
  stream per account, which is why multi-token setups exist.
  Source (derived from source code): https://deepwiki.com/LLM-Red-Team/deepseek-free-api/5.1-token-management
- OmniRoute's executor implements exactly this: `acquireAccessToken(userToken)`
  exchange, token cache, proactive re-exchange every 50 minutes
  (`sessionRefreshInterval: 50 * 60 * 1000`), and on `invalid`/`expired`
  it marks the session invalid and tells the user to get a new userToken.
  Source: https://raw.githubusercontent.com/diegosouzapw/OmniRoute/main/open-sse/executors/deepseek-web-with-auto-refresh.ts
- Older deepseek-free-api documentation treated the userToken itself as
  long-term valid ("DeepSeek's userToken values remain valid long-term");
  only the derived access token rotates hourly.
  Source: https://llm-red-team.github.io/free-api/freeapi/deepseek

## Error semantics (primary evidence)

- `GET /api/v0/users/current` reports auth failure inside an HTTP 200
  envelope: `{"code":40003,"msg":"Authorization Failed (invalid token)"}`.
  Code 40002 = missing token. So 40003 is DeepSeek's explicit
  invalid/expired classification for the userToken itself.
  Source: https://github.com/cheaper-inference/OmniRoute/issues/10993

## Same failure in upstream 9Router combo use

- 9Router issue #5542 reports the identical errors in normal combo traffic:
  `deepseek-v4-flash-think-search` — "session ended before completion
  (no FINISHED signal)" quite often, and `deepseek-v4-flash-think` —
  "No session ID: code=40003". The reporter's remedy: "you have to get a
  new token". Issue still open at research time.
  Source: https://github.com/decolua/9router/issues/5542

## Local observations (this host, 2026-12-06)

- Pasted token from the owner's real Chrome: worked for the first gateway
  probes, then `Authorization Failed` within ~20 minutes of automated calls.
- Host-profile tokens (Playwright Chromium headed on Xvfb, len=64): same
  pattern — initial probe(s) pass, then `Authorization Failed` /
  `No session id: code=40003`, and the browser profile itself ends up
  logged out (server-side session termination, not local expiry).
- Single spaced manual calls repeatedly passed; bursts (sync probing many
  variants) consistently preceded deaths.

## Assessment

1. **Yes, there is a deliberate server-side revocation/rotation mechanism.**
   The userToken is a revocable web-session credential; DeepSeek can and
   does invalidate it (40003) well before any nominal TTL when risk
   signals fire. The escalation session-ended -> Authorization Failed ->
   profile logged out is a session kill, not clock expiry.
2. **Playwright-vs-real-Chrome is not the primary cause.** The real-Chrome
   pasted token died the same way under gateway automation, and Playwright
   Chromium logins were accepted repeatedly. A fresh automation-flavored
   profile may lower initial trust (shorter leash), but unproven and
   secondary. The common factor in every death is automated executor
   traffic (probe bursts and/or combo calls), possibly compounded by
   concurrent use of the same account from another browser.
3. **Auto-refresh exchanges (OmniRoute-style) do not cure this.** They
   handle access-token TTL, but once DeepSeek returns 40003 for the
   userToken itself, only a fresh browser login helps — and under
   automated traffic that login's token tends to die again quickly.
4. **Implication for free-burst:** even a perfectly gentle sync (one
   health-check/day) only delays the inevitable if combo traffic itself
   is automated. Expect short token lifetimes measured in calls, not
   days; the health-check eviction path is the safety net, not a cure.

Open question for future evidence: whether a session used *only* from the
host browser profile (never concurrently from the owner's personal
browser, spaced single calls) survives materially longer. Not tested —
every observed token was used by the gateway executor.
