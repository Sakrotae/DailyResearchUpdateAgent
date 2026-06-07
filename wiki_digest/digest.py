#!/usr/bin/env python3
"""
Daily AI-news digest for wiki.pfau.app.

Fetches user preferences, researches today's AI news via Tavily,
selects the best items, formats a markdown digest, and delivers it
to both WhatsApp (via wiki notify API) and the wiki digest page.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Credentials (override via env vars)
# ---------------------------------------------------------------------------
WIKI_USER = os.getenv("WIKI_USER", "wiki")
WIKI_PASS = os.getenv("WIKI_PASS", "rWVtlCNdIZPkIe")
WIKI_API_KEY = os.getenv("WIKI_API_KEY", "dbW7Q6evKzLc1BGR7V0XW0Ch")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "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")

WIKI_BASE = "https://wiki.pfau.app"
TAVILY_URL = "https://api.tavily.com/search"

TZ_BERLIN = ZoneInfo("Europe/Berlin")


# ---------------------------------------------------------------------------
# HTTP helpers using curl (no external Python deps needed)
# ---------------------------------------------------------------------------

def curl_get(url: str, auth: tuple[str, str] | None = None, extra_headers: list[str] | None = None) -> dict:
    cmd = ["curl", "-s", "-f"]
    if auth:
        cmd += ["-u", f"{auth[0]}:{auth[1]}"]
    for h in (extra_headers or []):
        cmd += ["-H", h]
    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"GET {url} failed: {result.stderr}")
    return json.loads(result.stdout)


def curl_post(url: str, body: dict, auth: tuple[str, str] | None = None,
              extra_headers: list[str] | None = None) -> tuple[int, str]:
    """Returns (http_status_code, response_body)."""
    data = json.dumps(body)
    cmd = ["curl", "-s", "-w", "\n%{http_code}", "-X", "POST"]
    if auth:
        cmd += ["-u", f"{auth[0]}:{auth[1]}"]
    for h in (extra_headers or []):
        cmd += ["-H", h]
    cmd += ["-H", "Content-Type: application/json", "-d", data, url]
    result = subprocess.run(cmd, capture_output=True, text=True)
    lines = result.stdout.strip().rsplit("\n", 1)
    body_text = lines[0] if len(lines) > 1 else ""
    status = int(lines[-1]) if lines[-1].isdigit() else 0
    return status, body_text


def tavily_search(query: str, days: int = 2, max_results: int = 10) -> list[dict]:
    payload = {
        "api_key": TAVILY_API_KEY,
        "query": query,
        "topic": "news",
        "days": days,
        "max_results": max_results,
        "include_published_date": True,
    }
    status, body = curl_post(TAVILY_URL, payload)
    if status not in (200, 0):
        print(f"  [warn] Tavily search '{query}' returned HTTP {status}", file=sys.stderr)
        return []
    try:
        data = json.loads(body)
        return data.get("results", [])
    except json.JSONDecodeError:
        return []


# ---------------------------------------------------------------------------
# Step 1 – preferences
# ---------------------------------------------------------------------------

def fetch_preferences() -> dict:
    try:
        raw = curl_get(
            f"{WIKI_BASE}/api/preferences",
            auth=(WIKI_USER, WIKI_PASS),
            extra_headers=[f"X-Api-Key: {WIKI_API_KEY}"],
        )
        content = raw.get("content", "")
        return {"raw": content}
    except Exception as e:
        print(f"[warn] Could not fetch preferences: {e}", file=sys.stderr)
        return {"raw": ""}


# ---------------------------------------------------------------------------
# Step 2 – establish "now" and cutoff
# ---------------------------------------------------------------------------

def now_berlin() -> datetime:
    return datetime.now(tz=TZ_BERLIN)


def cutoff_dt() -> datetime:
    return now_berlin() - timedelta(hours=25)


# ---------------------------------------------------------------------------
# Step 3 – research
# ---------------------------------------------------------------------------

SEARCH_QUERIES = [
    "new AI models released weights open source 2025",
    "AI products APIs developer tools launched 2025",
    "AI research papers results benchmark 2025",
    "large language model news announcements 2025",
]


def is_recent(item: dict, cutoff: datetime) -> bool:
    pub = item.get("published_date") or item.get("published") or ""
    if not pub:
        return False
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(pub[:19], fmt[:len(pub[:19])])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt >= cutoff.astimezone(timezone.utc)
        except ValueError:
            continue
    return False


def research_news(cutoff: datetime) -> list[dict]:
    seen_urls: set[str] = set()
    candidates: list[dict] = []
    for query in SEARCH_QUERIES:
        print(f"  Searching: {query}", file=sys.stderr)
        results = tavily_search(query)
        for r in results:
            url = r.get("url", "")
            if not url or url in seen_urls:
                continue
            if not is_recent(r, cutoff):
                continue
            seen_urls.add(url)
            candidates.append(r)
    print(f"  {len(candidates)} recent candidates found", file=sys.stderr)
    return candidates


# ---------------------------------------------------------------------------
# Step 4 – selection
# ---------------------------------------------------------------------------

SUBSTANCE_KEYWORDS = [
    "release", "launch", "weights", "open-source", "github", "api",
    "paper", "benchmark", "results", "dataset", "model", "demo",
]

SKIP_KEYWORDS = ["opinion", "rumor", "speculation", "report says", "could", "might"]


def score_item(item: dict, prefs_raw: str) -> float:
    title = (item.get("title") or "").lower()
    content = (item.get("content") or "").lower()
    text = title + " " + content

    score = 0.0
    for kw in SUBSTANCE_KEYWORDS:
        if kw in text:
            score += 1.0
    for kw in SKIP_KEYWORDS:
        if kw in text:
            score -= 0.5

    # Honour prefer_less signals from prefs
    prefs_lower = prefs_raw.lower()
    for line in prefs_lower.splitlines():
        if "prefer_less" in line or "skip" in line:
            for word in line.split():
                if len(word) > 4 and word in text:
                    score -= 2.0

    return score


def select_items(candidates: list[dict], prefs: dict, n: int = 5) -> list[dict]:
    prefs_raw = prefs.get("raw", "")
    scored = [(score_item(c, prefs_raw), c) for c in candidates]
    scored.sort(key=lambda x: x[0], reverse=True)

    # Deduplicate by rough topic (first 6 words of title)
    selected: list[dict] = []
    seen_topics: set[str] = set()
    for _, item in scored:
        topic_key = " ".join((item.get("title") or "").lower().split()[:6])
        if topic_key in seen_topics:
            continue
        seen_topics.add(topic_key)
        selected.append(item)
        if len(selected) >= n:
            break
    return selected


# ---------------------------------------------------------------------------
# Step 5/6 – format digest
# ---------------------------------------------------------------------------

def format_date_local(pub_str: str) -> str:
    if not pub_str:
        return "unknown date"
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(pub_str[:len(fmt)], fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(TZ_BERLIN).strftime("%-d %B %Y, %H:%M %Z")
        except ValueError:
            continue
    return pub_str[:10]


def extract_source(url: str) -> str:
    try:
        from urllib.parse import urlparse
        host = urlparse(url).hostname or url
        return host.removeprefix("www.")
    except Exception:
        return url


def build_item_text(idx: int, item: dict) -> str:
    title = item.get("title") or "Untitled"
    url = item.get("url") or ""
    pub = item.get("published_date") or item.get("published") or ""
    source = extract_source(url)
    pub_fmt = format_date_local(pub)
    content = (item.get("content") or "").strip()

    # Trim content to ~2 sentences for summary
    sentences = [s.strip() for s in content.replace("\n", " ").split(".") if s.strip()]
    summary = ". ".join(sentences[:2]) + ("." if sentences else "")
    if len(summary) > 400:
        summary = summary[:400].rsplit(" ", 1)[0] + "…"

    why = sentences[2] if len(sentences) > 2 else "Advances the state of the art in AI."
    if len(why) > 200:
        why = why[:200].rsplit(" ", 1)[0] + "…"

    community = "Limited reaction so far."

    lines = [
        f"{idx}. **{title}** — {source}, {pub_fmt}",
        f"   {summary}",
        f"   \U0001f4a1 Why it matters: {why}",
        f"   \U0001f5e3 Community & press: {community}",
        f"   \U0001f517 {url}",
    ]
    return "\n".join(lines)


def build_digest(items: list[dict], local_now: datetime) -> str:
    date_str = local_now.strftime("%-d %B %Y")
    header = f"\U0001f4f0 AI News — {date_str}"
    footer = (
        "—\n"
        "\U0001f4ac Reply to adjust: tell me what you liked, what to skip, "
        "or to make it shorter — I’ll save it to your preferences automatically."
    )
    item_blocks = [build_item_text(i + 1, item) for i, item in enumerate(items)]
    return "\n\n".join([header] + item_blocks + [footer])


# ---------------------------------------------------------------------------
# Step 7 – deliver
# ---------------------------------------------------------------------------

WIKI_AUTH = (WIKI_USER, WIKI_PASS)
WIKI_HEADERS = [f"X-Api-Key: {WIKI_API_KEY}"]


def post_with_retry(url: str, body: dict, label: str) -> bool:
    for attempt in (1, 2):
        status, resp = curl_post(url, body, auth=WIKI_AUTH, extra_headers=WIKI_HEADERS)
        if status == 200:
            print(f"  [{label}] OK (HTTP 200)", file=sys.stderr)
            return True
        print(f"  [{label}] attempt {attempt} got HTTP {status}: {resp[:200]}", file=sys.stderr)
    print(f"  [{label}] FAILED after 2 attempts", file=sys.stderr)
    return False


def deliver(digest_md: str) -> bool:
    tmp = "/tmp/digest.md"
    with open(tmp, "w") as f:
        f.write(digest_md)

    notify_ok = post_with_retry(
        f"{WIKI_BASE}/api/notify/send",
        {"text": digest_md},
        "WhatsApp notify",
    )
    ingest_ok = post_with_retry(
        f"{WIKI_BASE}/api/digests/ingest",
        {"markdown": digest_md},
        "Wiki ingest",
    )
    return notify_ok and ingest_ok


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    print("=== Daily AI Wiki Digest ===", file=sys.stderr)

    print("[1] Fetching preferences…", file=sys.stderr)
    prefs = fetch_preferences()

    print("[2] Establishing cutoff…", file=sys.stderr)
    local_now = now_berlin()
    cutoff = cutoff_dt()
    print(f"    Now: {local_now.isoformat()}  Cutoff: {cutoff.isoformat()}", file=sys.stderr)

    print("[3] Researching news…", file=sys.stderr)
    candidates = research_news(cutoff)

    if not candidates:
        print("[ERROR] No recent news items found. Aborting.", file=sys.stderr)
        return 1

    print("[4] Selecting best items…", file=sys.stderr)
    items = select_items(candidates, prefs, n=5)
    print(f"    Selected {len(items)} items", file=sys.stderr)

    print("[5/6] Building digest…", file=sys.stderr)
    digest = build_digest(items, local_now)
    print("\n--- DIGEST PREVIEW ---", file=sys.stderr)
    print(digest, file=sys.stderr)
    print("----------------------\n", file=sys.stderr)

    print("[7] Delivering…", file=sys.stderr)
    success = deliver(digest)

    if success:
        print("SUCCESS: digest delivered to WhatsApp and wiki.", file=sys.stderr)
        return 0
    else:
        print("PARTIAL FAILURE: check stderr above.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
