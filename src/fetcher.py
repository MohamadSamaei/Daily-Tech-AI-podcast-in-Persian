import calendar
import html
import json
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import requests
import trafilatura
from google import genai
from google.genai import types

from config_loader import get_secret

GEMINI_MODEL = "gemini-3.5-flash-lite"

RSS_FEEDS = [
    "https://hnrss.org/newest?q=AI+OR+LLM+OR+Agent&points=50",
    "https://openai.com/blog/rss.xml",
    "https://blog.google/technology/ai/rss/",
    "https://huggingface.co/blog/feed.xml",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
]


def _normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "ref")
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        path,
        "",
        urlencode(clean_query),
        "",
    ))


def _source_name(feed_url: str) -> str:
    host = urlparse(feed_url).netloc.lower().replace("www.", "")
    mapping = {
        "hnrss.org": "Hacker News",
        "openai.com": "OpenAI",
        "blog.google": "Google AI Blog",
        "huggingface.co": "Hugging Face",
        "theverge.com": "The Verge",
    }
    return mapping.get(host, host)


def _strip_html(raw: str, max_len: int = 320) -> str:
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _extract_hn_signals(summary_html: str) -> tuple[int | None, int | None]:
    points_match = re.search(r"Points:\s*(\d+)", summary_html or "", flags=re.IGNORECASE)
    comments_match = re.search(r"Comments:\s*(\d+)", summary_html or "", flags=re.IGNORECASE)
    points = int(points_match.group(1)) if points_match else None
    comments = int(comments_match.group(1)) if comments_match else None
    return points, comments


def _is_transient_error(err: Exception) -> bool:
    msg = str(err).lower()
    keywords = (
        "503",
        "429",
        "unavailable",
        "resource_exhausted",
        "overloaded",
        "deadline",
        "timeout",
        "timed out",
        "internal",
    )
    return any(k in msg for k in keywords)


def _fetch_hn_algolia_fallback(hours: int, min_points: int = 50) -> list[dict]:
    cutoff_ts = int((datetime.now(timezone.utc) - timedelta(hours=hours)).timestamp())
    try:
        resp = requests.get(
            "https://hn.algolia.com/api/v1/search",
            params={
                "tags": "story",
                "numericFilters": f"created_at_i>{cutoff_ts},points>={min_points}",
                "hitsPerPage": 100,
            },
            timeout=15,
        )
        resp.raise_for_status()
        hits = resp.json().get("hits", [])
    except Exception as e:
        print(f"[Fetcher] HN Algolia fallback failed: {e}")
        return []

    items = []
    for h in hits:
        url = (h.get("url") or "").strip()
        if not url:
            continue
        created = h.get("created_at_i")
        pub_date = datetime.fromtimestamp(created, tz=timezone.utc) if created else None
        items.append({
            "title": html.unescape(str(h.get("title", "Untitled"))).strip(),
            "url": _normalize_url(url) or url,
            "source": "Hacker News",
            "pub_date": pub_date,
            "summary": _strip_html(h.get("story_text") or ""),
            "hn_points": h.get("points"),
            "hn_comments": h.get("num_comments"),
        })
    return items


def _collect_candidates(hours: int) -> list[dict]:
    cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours)
    candidates_by_url: dict[str, dict] = {}

    for feed_url in RSS_FEEDS:
        source = _source_name(feed_url)
        print(f"[Fetcher] Checking: {feed_url}")

        in_window = None
        total_feed = 0

        try:
            resp = requests.get(
                feed_url,
                timeout=15,
                headers={"User-Agent": "DailyAIPodcast/1.0"},
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"[Fetcher] Error fetching feed {feed_url}: {e}")
            if source == "Hacker News":
                print("[Fetcher] Trying HN Algolia API fallback...")
                in_window = _fetch_hn_algolia_fallback(hours=hours, min_points=50)
                total_feed = len(in_window)
                if not in_window:
                    continue
            else:    
                continue
        
        if in_window is None:

            in_window = []
            for entry in feed.entries:
                url = (entry.get("link") or "").strip()
                if not url:
                    continue

                published_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
                pub_date = None
                if published_parsed:
                    pub_date = datetime.fromtimestamp(calendar.timegm(published_parsed), tz=timezone.utc)
                    if pub_date < cutoff_time:
                        continue

                raw_summary = entry.get("summary") or entry.get("description") or ""
                hn_points, hn_comments = (None, None)
                if source == "Hacker News":
                    hn_points, hn_comments = _extract_hn_signals(raw_summary)

                in_window.append({
                    "title": html.unescape(str(entry.get("title", "Untitled"))).strip(),
                    "url": _normalize_url(url) or url,
                    "source": source,
                    "pub_date": pub_date,
                    "summary": _strip_html(raw_summary),
                    "hn_points": hn_points,
                    "hn_comments": hn_comments,
                })

        # اگر یک فید خیلی شلوغ باشد، برای HN بیشترین امتیاز و برای بقیه تازه‌ترین‌ها نگه داشته می‌شوند
        per_feed_limit = 25 if source == "Hacker News" else 12
        if source == "Hacker News":
            in_window.sort(
                key=lambda x: (x["hn_points"] or 0, x["pub_date"].timestamp() if x["pub_date"] else 0.0),
                reverse=True,
            )
        else:
            in_window.sort(
                key=lambda x: x["pub_date"].timestamp() if x["pub_date"] else 0.0,
                reverse=True,
            )
        selected_from_feed = in_window[:per_feed_limit]
        print(f"[Fetcher] {source}: {len(selected_from_feed)} candidate(s) in last {hours}h (total feed: {total_feed})")

        for item in selected_from_feed:
            key = item["url"]
            if key in candidates_by_url:
                existing = candidates_by_url[key]
                # ادغام سیگنال امتیاز HN با نسخه منبع اصلی
                if item["hn_points"] is not None and (
                    existing["hn_points"] is None or item["hn_points"] > existing["hn_points"]
                ):
                    existing["hn_points"] = item["hn_points"]
                    existing["hn_comments"] = item["hn_comments"]
                if existing["source"] == "Hacker News" and item["source"] != "Hacker News":
                    existing["source"] = item["source"]
                    if len(item["summary"]) > len(existing["summary"]):
                        existing["summary"] = item["summary"]
                continue
            candidates_by_url[key] = item

    return list(candidates_by_url.values())


def _parse_selected_ids(raw_text: str, total_count: int) -> list[int]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    data = json.loads(text)
    if isinstance(data, dict):
        for val in data.values():
            if isinstance(val, list):
                data = val
                break

    if not isinstance(data, list):
        return []

    seen = set()
    ids = []
    for item in data:
        if isinstance(item, dict):
            item = item.get("id")
        if isinstance(item, int) and not isinstance(item, bool):
            if 0 <= item < total_count and item not in seen:
                seen.add(item)
                ids.append(item)
    return ids


def _rank_candidates_with_llm(candidates: list[dict], pick_count: int, retries: int = 3) -> list[int] | None:
    api_key = get_secret("gemini", "api_key", "GEMINI_API_KEY")
    if not api_key:
        print("[Fetcher] Warning: Missing GEMINI_API_KEY; using round-robin fallback.")
        return None

    lines = []
    for idx, c in enumerate(candidates):
        date_str = c["pub_date"].strftime("%Y-%m-%d %H:%M UTC") if c["pub_date"] else "unknown date"
        hn_info = ""
        if c["hn_points"] is not None:
            hn_info = f" | HN Points: {c['hn_points']}, Comments: {c['hn_comments'] or 0}"
        lines.append(
            f"[{idx}] Source: {c['source']} | Date: {date_str}{hn_info}\n"
            f"Title: {c['title']}\n"
            f"Summary: {c['summary']}"
        )

    candidates_block = "\n\n".join(lines)

    prompt = f"""
You are the senior editor of a technical daily AI podcast for software and AI engineers.
Below is a list of candidate articles collected from RSS feeds.

Select and rank the BEST, most important articles (up to {pick_count} items), ordered from MOST important to LEAST important.

Selection rules:
1. Relevance (semantic, NOT keyword-only): Include genuinely relevant articles about AI, ML, LLMs, agents, AI research, AI coding/tooling, inference/training infrastructure, benchmarks, open-weights releases, or major AI industry/security/policy news — even if the word "AI" is not in the title.
2. Exclude noise: Drop consumer gadget roundups, shopping/gift guides, generic tech "favorite apps/things" lists (e.g., Installer roundups), thin fluff, or off-topic posts.
3. Importance & engineering depth: Strongly prioritize hands-on ML/AI engineering, model/architecture releases, inference/training infrastructure (e.g., vLLM, CUDA, kernels, LoRA, embeddings), open-weights/open-source tools, and empirical research studies. Treat legal, antitrust, policy, or corporate-drama stories as secondary — include at most ONE only if no strong technical alternative remains.
4. Deduplication & diversity: If multiple candidates cover the same underlying story, keep ONLY the single best/most primary source. Aim for at most 2 articles from the same source when other sources have strong technical candidates (unless a source has an exceptional flagship release).

Output format:
Return ONLY a valid JSON array of integer IDs ordered from most important to least important (e.g., [4, 0, 12, 7]).

Candidates:
{candidates_block}
"""

    client = genai.Client(api_key=api_key)
    for attempt in range(retries):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            selected = _parse_selected_ids(response.text, len(candidates))
            print(f"[Fetcher] LLM triage ranked {len(selected)}/{len(candidates)} candidate(s).")
            return selected
        except Exception as e:
            print(f"[Fetcher] Triage error (attempt {attempt + 1}/{retries}): {e}")
            if attempt < retries - 1:
                if _is_transient_error(e):
                    wait_sec = min(30, 4 * (2 ** attempt)) + random.uniform(0, 1.5)
                    time.sleep(wait_sec)
                else:
                    time.sleep(2)

    return None


def _round_robin_fallback(candidates: list[dict]) -> list[int]:
    by_source: dict[str, list[int]] = defaultdict(list)
    for idx, c in enumerate(candidates):
        by_source[c["source"]].append(idx)

    for idxs in by_source.values():
        idxs.sort(
            key=lambda i: (
                candidates[i]["hn_points"] or 0,
                candidates[i]["pub_date"].timestamp() if candidates[i]["pub_date"] else 0.0,
            ),
            reverse=True,
        )

    ordered = []
    sources = list(by_source.keys())
    while any(by_source[s] for s in sources):
        for s in sources:
            if by_source[s]:
                ordered.append(by_source[s].pop(0))
    return ordered


def fetch_recent_articles(hours=72, max_articles=8, return_unselected: bool = False):
    candidates = _collect_candidates(hours=hours)
    if not candidates:
        return ([], []) if return_unselected else []

    print(f"[Fetcher] Total unique candidates collected: {len(candidates)}")
    target_pool = min(len(candidates), max_articles + 6)

    ranked_ids = _rank_candidates_with_llm(candidates, pick_count=target_pool)
    used_llm = ranked_ids is not None
    if not used_llm:
        print("[Fetcher] Warning: Falling back to round-robin ordering across feeds.")
        ranked_ids = _round_robin_fallback(candidates)

    articles = []
    selected_indices = set()
    scrape_failed_indices = set()

    for idx in ranked_ids:
        if len(articles) >= max_articles:
            break

        cand = candidates[idx]
        url = cand["url"]
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            print(f"[Fetcher] Skipped (download failed): {url}")
            scrape_failed_indices.add(idx)
            continue

        clean_text = trafilatura.extract(downloaded, include_comments=False, include_tables=True)
        if clean_text and len(clean_text) > 300:
            selected_indices.add(idx)
            articles.append({
                "title": cand["title"],
                "url": url,
                "content": clean_text[:12000],
            })
            hn_tag = f" [HN: {cand['hn_points']}]" if cand["hn_points"] is not None else ""
            print(f"[Fetcher] Selected #{len(articles)} ({cand['source']}{hn_tag}): {cand['title']}")
        else:
            print(f"[Fetcher] Skipped (too short/blocked): {url}")
            scrape_failed_indices.add(idx)

    if not return_unselected:
        return articles

    unselected = []
    ranked_set = set(ranked_ids)

    # 1. رتبه‌های بعدی و لینک‌های اسکرپ‌نشده (به همان ترتیب رتبه‌بندی)
    for rank_pos, idx in enumerate(ranked_ids, start=1):
        if idx in selected_indices:
            continue
        status = "scrape_failed" if idx in scrape_failed_indices else "reserve"
        if not used_llm and status == "reserve":
            status = "reserve_fallback"
        unselected.append({
            **candidates[idx],
            "status": status,
            "rank": rank_pos,
        })

    # 2. سایر نامزدهایی که اصلاً وارد لیست رتبه‌بندی برتر نشدند
    other_items = []
    for idx, cand in enumerate(candidates):
        if idx in selected_indices or idx in ranked_set:
            continue
        other_items.append({
            **cand,
            "status": "filtered_out",
            "rank": None,
        })
    other_items.sort(
        key=lambda x: (
            x["source"],
            -(x["hn_points"] or 0),
            -(x["pub_date"].timestamp() if x["pub_date"] else 0.0),
        )
    )
    unselected.extend(other_items)

    print(f"[Fetcher] Unselected candidates captured: {len(unselected)}")
    return articles, unselected
