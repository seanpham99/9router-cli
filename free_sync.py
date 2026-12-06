#!/usr/bin/env python3
"""Sync live-verified free chat models into 9Router's `free-burst` combo.

Every candidate is harvested from 9Router's `/v1/models` (plus OpenRouter's free
catalog prefixed with `openrouter/`) and must pass a live gateway probe using
streaming, tools, and `reasoning_effort` before entering `free-burst`.

Tier B exception: chat models of a provider whose 9Router quota tracker
(`/api/usage/<connectionId>`) reports a finite, non-hidden quota with
remaining > 0 are candidates regardless of model name. Tier B incumbents are
retained after a health-check (probe incumbents until one passes), so a
daily sync cannot burn a monthly quota just by probing. Set
`NINEROUTER_FREE_SYNC_DRY_RUN=1` to preview the update without writing the DB.

deepseek-web is deliberately NOT harvested: automated gateway traffic gets
its web session revoked server-side (observed 3x, including the
host-profile token; see research/deepseek-web-token-revocation.md).
`deepseek_token_refresh.mjs` + cron keep its DB token fresh for manual
calls only.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

DB_PATH = os.environ.get(
    "NINEROUTER_DB_PATH",
    os.path.expanduser("~/.9router/db/data.sqlite"),
)
COMBO_NAME = os.environ.get("NINEROUTER_FREE_COMBO", "free-burst")
GATEWAY_URL = os.environ.get("NINEROUTER_URL", "http://localhost:20128").rstrip("/")
MAX_PER_PROVIDER = 2
PROBE_TIMEOUT_S = 8.0
PROVIDER_PROBE_DELAY_S = 0.4

# providerConnections.provider -> /v1/models `owned_by` alias, for providers
# whose alias differs from the connection name (verified live 2026-12-06).
# Providers not listed here are matched by identity (owned_by == provider).
QUOTA_PROVIDER_ALIASES = {
    "bazaarlink": "bzl",
    "cline": "cl",
    "cloudflare-ai": "cf",
    "codebuddy-intl": "cbai",
    "codex": "cx",
    "commandcode": "cmc",
    "deepseek": "ds",
    "github": "gh",
    # "zed" intentionally unmapped: its chat models are billed per token
    # (usage payload says so), and its only tracker quota is unlimited
    # edit predictions, which never qualifies anyway.
    "kiro": "kr",
    "kilocode": "kc",
    "opencode-go": "ocg",
    "opencode-zen": "ocz",
    "vercel-ai-gateway": "vercel",
}

GROQ_FREE_IDS = frozenset(
    {
        "groq/llama-3.3-70b-versatile",
        "groq/llama-3.1-8b-instant",
        "groq/mixtral-8x7b-32768",
        "groq/gemma2-9b-it",
        "groq/llama-guard-4-12b",
        "groq/qwen/qwen3-32b",
        "groq/openai/gpt-oss-120b",
        "groq/openai/gpt-oss-20b",
    }
)

# Non-chat / specialized endpoints that must never enter a chat+tools combo.
NON_CHAT_TOKENS = (
    "image",
    "tts",
    "embed",
    "pii",
    "starcoder",
    "guard",
    "clef",
    "audio",
    "video",
    "moderation",
    "rerank",
)

PROBE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Connectivity check",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }
]

CREATE_EXCLUDED_TABLE = """
CREATE TABLE IF NOT EXISTS excluded_models (
    model_id TEXT PRIMARY KEY,
    provider TEXT,
    excluded_at TEXT,
    last_probe_at TEXT,
    last_probe_status TEXT
)
"""


def _gateway_key() -> str | None:
    """Read NINEROUTER_KEY from env, falling back to ~/.hermes/.env (cron context)."""
    key = os.environ.get("NINEROUTER_KEY")
    if key:
        return key
    try:
        with open(os.path.expanduser("~/.hermes/.env"), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("NINEROUTER_KEY="):
                    return (
                        line.strip()
                        .split("=", 1)[1]
                        .strip()
                        .strip('"')
                        .strip("'")
                    )
    except OSError:
        return None
    return None


def get_active_providers(conn: sqlite3.Connection) -> set[str]:
    """Provider names with at least one active connection in 9Router."""
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT provider FROM providerConnections WHERE isActive=1")
    return {row[0] for row in cur.fetchall()}


def quota_is_usable(quotas: object, hidden_names: object = ()) -> bool:
    """True if any finite, non-hidden quota still has room.

    `unlimited=True` quotas never qualify: the tracker sets that flag with
    `total=0` when it does not model the limit (e.g. commandcode "Credits"),
    which says nothing about whether use is actually free.
    """
    if not isinstance(quotas, dict):
        return False
    hidden: set[str] = set()
    if isinstance(hidden_names, (list, tuple, set, frozenset)):
        hidden = {str(name) for name in hidden_names}
    for name, quota in quotas.items():
        if name in hidden or not isinstance(quota, dict):
            continue
        if quota.get("unlimited") is True:
            continue
        try:
            total = float(quota.get("total"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if total <= 0:
            continue
        remaining = quota.get("remaining")
        if remaining is not None:
            try:
                if float(remaining) > 0:
                    return True
            except (TypeError, ValueError):
                continue
            continue
        used = quota.get("used")
        if used is not None:
            try:
                if float(used) < total:
                    return True
            except (TypeError, ValueError):
                continue
    return False


def quota_hidden_names(settings_data: object, provider: str) -> set[str]:
    """Quota names the owner hid for this provider (`quotaVisibility`)."""
    if not isinstance(settings_data, dict):
        return set()
    visibility = settings_data.get("quotaVisibility")
    if not isinstance(visibility, dict):
        return set()
    entry = visibility.get(provider)
    if isinstance(entry, dict):
        names = entry.get("hidden") or []
    elif isinstance(entry, (list, tuple, set)):
        names = entry
    else:
        return set()
    return {str(name) for name in names}


def _cli_token() -> str | None:
    """Derive the local dashboard API token the way 9Router's CLI does.

    token = sha256(machine-id + "9r-cli-auth" + cli-secret)[:16], read from
    ~/.9router/machine-id and ~/.9router/auth/cli-secret. Never printed.
    """
    try:
        with open(os.path.expanduser("~/.9router/machine-id"), encoding="utf-8") as fh:
            machine_id = fh.read().strip()
        with open(
            os.path.expanduser("~/.9router/auth/cli-secret"), encoding="utf-8"
        ) as fh:
            cli_secret = fh.read().strip()
    except OSError:
        return None
    if not machine_id or not cli_secret:
        return None
    return hashlib.sha256(
        (machine_id + "9r-cli-auth" + cli_secret).encode("utf-8")
    ).hexdigest()[:16]


def fetch_quota_usable_aliases(conn: sqlite3.Connection) -> set[str]:
    """Aliases (`owned_by`) of providers with a usable finite quota.

    Reads each active connection's quota tracker payload. Any failure
    (missing token files, HTTP error, malformed payload) skips that
    provider and falls back to the name-based Tier A rules.
    """
    token = _cli_token()
    if not token:
        print("WARN: quota tracker unavailable (local token files missing); Tier A only")
        return set()
    cur = conn.cursor()
    cur.execute("SELECT data FROM settings LIMIT 1")
    row = cur.fetchone()
    try:
        settings_data = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        settings_data = {}
    cur.execute(
        "SELECT id, provider FROM providerConnections WHERE isActive=1 ORDER BY provider"
    )
    aliases: set[str] = set()
    for connection_id, provider in cur.fetchall():
        try:
            req = urllib.request.Request(
                f"{GATEWAY_URL}/api/usage/{connection_id}",
                headers={"x-9r-cli-token": token},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.load(resp)
        except Exception as exc:
            print(f"WARN: quota tracker for {provider} failed: {exc}")
            continue
        quotas = payload.get("quotas") if isinstance(payload, dict) else None
        if quota_is_usable(quotas, quota_hidden_names(settings_data, provider)):
            aliases.add(QUOTA_PROVIDER_ALIASES.get(provider, provider))
    return aliases


def fetch_9router_candidates(
    key: str,
    quota_aliases: frozenset[str] = frozenset(),
) -> list[tuple[str, str, bool]]:
    """Harvest free/chat-capable candidates from 9Router's `/v1/models`.

    Returns `(owned_by, model_id, probe_on_entry)` tuples. Tier B models
    belong to a quota-tracked provider with usable finite quota (see
    `fetch_quota_usable_aliases`) and qualify regardless of name.
    """
    req = urllib.request.Request(
        f"{GATEWAY_URL}/v1/models",
        headers={"Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)

    candidates: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    for entry in data.get("data", []):
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "")
        owned_by = str(entry.get("owned_by") or mid.split("/")[0])
        if not mid or owned_by == "combo" or mid in seen:
            continue
        low = mid.lower()
        if any(tok in low for tok in NON_CHAT_TOKENS):
            continue
        caps = entry.get("capabilities")
        if isinstance(caps, dict) and caps.get("tools") is False:
            continue
        # Blanket-free providers: free-tier APIs. deepseek-web is excluded on
        # purpose (see module docstring): automated traffic revokes its web
        # session server-side, so it is never harvested or probed here.
        is_probe_on_entry = owned_by in quota_aliases
        is_candidate = (
            is_probe_on_entry
            or ":free" in low
            or "-free" in low
            or "/free" in low
            or mid in GROQ_FREE_IDS
            or owned_by in ("gemini", "nvidia", "mmf")
            or (owned_by == "ollama" and ":cloud" in low)
        )
        if is_candidate:
            seen.add(mid)
            candidates.append((owned_by, mid, is_probe_on_entry))
    return candidates


def fetch_openrouter_candidates() -> list[tuple[str, str, bool]]:
    """Fetch OpenRouter zero-cost models prefixed as `openrouter/<id>`."""
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"User-Agent": "9router-free-sync/2.0"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)

    out: list[tuple[str, str, bool]] = []
    for entry in data.get("data", []):
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "")
        if not mid or mid == "openrouter/free":
            continue
        low = mid.lower()
        if any(tok in low for tok in NON_CHAT_TOKENS):
            continue
        pricing = entry.get("pricing") or {}
        try:
            prompt_cost = float(pricing.get("prompt", "1"))
            comp_cost = float(pricing.get("completion", "1"))
        except (TypeError, ValueError):
            continue
        if prompt_cost == 0 and comp_cost == 0:
            out.append(("openrouter", f"openrouter/{mid}", False))
    return sorted(out)


def probe_gateway(
    model_id: str,
    key: str,
    timeout: float = PROBE_TIMEOUT_S,
) -> tuple[bool, float, str]:
    """Probe one route with streaming + tools + reasoning_effort.

    Returns `(ok, latency_s, reason)`.
    """
    payload = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "tools": PROBE_TOOLS,
            "reasoning_effort": "medium",
            "stream": True,
            "max_tokens": 24,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{GATEWAY_URL}/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False, time.monotonic() - t0, f"http_{resp.status}"
            chunk = resp.read(2048).decode("utf-8", errors="replace")
        dt = time.monotonic() - t0
        if "data:" not in chunk or '"choices"' not in chunk:
            return False, dt, "bad_sse_payload"
        return True, dt, "ok"
    except urllib.error.HTTPError as exc:
        dt = time.monotonic() - t0
        return False, dt, f"http_{exc.code}"
    except Exception as exc:
        dt = time.monotonic() - t0
        return False, dt, type(exc).__name__


def probe_by_provider(
    candidates: list[tuple[str, str, bool]],
    key: str,
    incumbent_ids: frozenset[str] = frozenset(),
) -> tuple[dict[str, float], list[tuple[str, str]], int]:
    """Probe providers concurrently while pacing requests within each provider.

    Probe-on-entry models (quota-tracked Tier B providers)
    are probed gently. Incumbents are health-checked first: probe incumbent
    models in list order until one passes (the rest are retained unprobed);
    if every incumbent fails, the provider's session is dead for this run —
    no further probes for that owner, retained-failure incumbents are
    dropped individually. New models are probed until `MAX_PER_PROVIDER`
    models pass in total or 25 probes were made. Probing every model daily
    would burn the quota being harvested, and a 14-model burst is what
    kills fragile web sessions.
    """
    grouped: dict[str, list[tuple[str, bool]]] = {}
    for owner, mid, probe_on_entry in candidates:
        grouped.setdefault(owner, []).append((mid, probe_on_entry))

    passing: dict[str, float] = {}
    dropped: list[tuple[str, str]] = []
    probes = 0

    def _run_group(
        models: list[tuple[str, bool]],
    ) -> tuple[dict[str, float], list[tuple[str, str]], int]:
        ok_map: dict[str, float] = {}
        fail_list: list[tuple[str, str]] = []
        group_probes = 0
        entry_probes = 0
        passes = 0

        def _probe(mid: str, probe_on_entry: bool) -> bool:
            nonlocal group_probes, entry_probes
            if group_probes > 0:
                time.sleep(PROVIDER_PROBE_DELAY_S)
            group_probes += 1
            if probe_on_entry:
                entry_probes += 1
            ok, dt, reason = probe_gateway(mid, key)
            if ok:
                ok_map[mid] = dt
            else:
                fail_list.append((mid, reason))
            return ok

        # Probe-on-entry incumbents first: health-check until one passes.
        incumbents = [m for m, poe in models if poe and m in incumbent_ids]
        others = [(m, poe) for m, poe in models if not (poe and m in incumbent_ids)]
        owner_dead = False
        if incumbents:
            alive = False
            for mid in incumbents:
                if alive:
                    ok_map[mid] = 0.0
                    passes += 1
                    continue
                if _probe(mid, True):
                    passes += 1
                    alive = True
            owner_dead = not alive

        for mid, probe_on_entry in others:
            if probe_on_entry and owner_dead:
                continue
            if probe_on_entry and (passes >= MAX_PER_PROVIDER or entry_probes >= 25):
                continue
            if _probe(mid, probe_on_entry):
                passes += 1
        return ok_map, fail_list, group_probes

    if not grouped:
        return passing, dropped, probes

    with ThreadPoolExecutor(max_workers=min(8, len(grouped))) as pool:
        futures = [pool.submit(_run_group, mids) for mids in grouped.values()]
        for fut in as_completed(futures):
            ok_map, fail_list, group_probes = fut.result()
            passing.update(ok_map)
            dropped.extend(fail_list)
            probes += group_probes

    return passing, dropped, probes


def cap_per_provider(
    passing_latencies: dict[str, float],
    max_per: int = MAX_PER_PROVIDER,
) -> list[str]:
    """Keep up to `max_per` fastest verified models per provider prefix."""
    by_prov: dict[str, list[tuple[float, str]]] = {}
    for mid, dt in passing_latencies.items():
        prov = mid.split("/")[0] if "/" in mid else mid
        by_prov.setdefault(prov, []).append((dt, mid))
    kept: list[str] = []
    for entries in by_prov.values():
        entries.sort(key=lambda item: (item[0], item[1]))
        kept.extend(mid for _, mid in entries[:max_per])
    return sorted(kept)


def sync_excluded_table(
    conn: sqlite3.Connection,
    passing: set[str],
    dropped: list[tuple[str, str]],
) -> None:
    """Record failed probe reasons and clear any model that recovered."""
    cur = conn.cursor()
    cur.execute(CREATE_EXCLUDED_TABLE)
    now_iso = datetime.now(timezone.utc).isoformat()
    for mid in passing:
        cur.execute("DELETE FROM excluded_models WHERE model_id=?", (mid,))
    for mid, reason in dropped:
        prov = mid.split("/")[0] if "/" in mid else mid
        cur.execute(
            """
            INSERT OR REPLACE INTO excluded_models
                (model_id, provider, excluded_at, last_probe_at, last_probe_status)
            VALUES (?, ?, COALESCE((SELECT excluded_at FROM excluded_models WHERE model_id=?), ?), ?, ?)
            """,
            (mid, prov, mid, now_iso, now_iso, reason),
        )
    conn.commit()


def main() -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    dry_run = os.environ.get("NINEROUTER_FREE_SYNC_DRY_RUN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    key = _gateway_key()
    if not key:
        print("FAIL: NINEROUTER_KEY unavailable")
        sys.exit(1)

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT models FROM combos WHERE name=?", (COMBO_NAME,))
    row = cur.fetchone()
    if not row:
        conn.close()
        print(f"FAIL: Combo '{COMBO_NAME}' not found")
        sys.exit(1)

    current_combo = json.loads(row[0])
    current_set = set(current_combo)
    active = get_active_providers(conn)
    quota_aliases = fetch_quota_usable_aliases(conn)

    try:
        candidates = fetch_9router_candidates(key, frozenset(quota_aliases))
    except Exception as exc:
        conn.close()
        print(f"FAIL: could not read 9Router /v1/models: {exc}")
        sys.exit(1)

    seen_ids = {mid for _, mid, _ in candidates}
    if "openrouter" in active:
        try:
            for owner, mid, is_tier_b in fetch_openrouter_candidates():
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    candidates.append((owner, mid, is_tier_b))
        except Exception as exc:
            print(f"WARN: OpenRouter fetch failed: {exc}")

    passing_latencies, dropped, probes = probe_by_provider(
        candidates, key, frozenset(current_set)
    )
    if not dry_run:
        sync_excluded_table(conn, set(passing_latencies), dropped)

    if not passing_latencies:
        conn.close()
        print(
            f"WARN [{now}]: 0/{len(candidates)} candidates passed probe; keeping existing '{COMBO_NAME}' unchanged"
        )
        sys.exit(1)

    final_models = cap_per_provider(passing_latencies)
    final_set = set(final_models)
    new_additions = sorted(final_set - current_set)
    removed = sorted(current_set - final_set)

    if dry_run:
        print(
            f"DRY RUN [{now}]: '{COMBO_NAME}' would become {len(final_models)} models "
            f"(probed {probes}, {len(passing_latencies)} passed, "
            f"quota-tracked usable: {', '.join(sorted(quota_aliases)) or 'none'}); "
            "no DB write performed"
        )
        if new_additions:
            print(
                "  + Would add: "
                + ", ".join(f"{m} ({passing_latencies[m]:.2f}s)" for m in new_additions)
            )
        if removed:
            print(f"  - Would remove: {', '.join(removed)}")
        if not new_additions and not removed:
            print("  = Would be unchanged")
        conn.close()
        return

    if not new_additions and not removed:
        conn.close()
        return

    cur.execute(
        "UPDATE combos SET models=?, updatedAt=? WHERE name=?",
        (
            json.dumps(final_models),
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            COMBO_NAME,
        ),
    )
    conn.commit()
    conn.close()

    parts = [
        f"[{now}] Updated '{COMBO_NAME}': {len(final_models)} verified free models "
        f"(probed {probes}, {len(passing_latencies)} passed)"
    ]
    if quota_aliases:
        parts.append(
            "  = Quota-tracked usable: " + ", ".join(sorted(quota_aliases))
        )
    if new_additions:
        parts.append(
            "  + Added: "
            + ", ".join(f"{m} ({passing_latencies[m]:.2f}s)" for m in new_additions)
        )
    if removed:
        parts.append(f"  - Removed: {', '.join(removed)}")
    prov_counts: dict[str, int] = {}
    for mid in final_models:
        prov = mid.split("/")[0]
        prov_counts[prov] = prov_counts.get(prov, 0) + 1
    parts.append(
        "  = Per-provider: "
        + ", ".join(f"{p}:{c}" for p, c in sorted(prov_counts.items()))
    )
    print("\n".join(parts))


if __name__ == "__main__":
    main()
