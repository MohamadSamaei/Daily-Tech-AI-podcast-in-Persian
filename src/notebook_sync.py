import asyncio
import inspect
import os
from datetime import datetime
from pathlib import Path
import trafilatura
from notebooklm import NotebookLMClient
from notebooklm.auth import AuthTokens


def _load_auth():
    # برای اجرای ابری در GitHub Actions (محتوای storage_state.json در Secret)
    env_storage_json = os.environ.get("NOTEBOOKLM_STORAGE_STATE")
    if env_storage_json and env_storage_json.strip():
        storage_path = Path.home() / ".notebooklm" / "storage_state.json"
        storage_path.parent.mkdir(parents=True, exist_ok=True)
        storage_path.write_text(env_storage_json.strip(), encoding="utf-8")
        return AuthTokens.from_storage(storage_path)

    # در لوکال بدون مسیر ثابت تا خود کتابخانه مسیر واقعی سشن را پیدا کند
    return AuthTokens.from_storage()


def _try_scrape_fulltext(url: str) -> str | None:
    if not url:
        return None
    try:
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None
        clean_text = trafilatura.extract(downloaded, include_comments=False, include_tables=True)
        if clean_text and len(clean_text) > 300:
            return clean_text[:12000]
    except Exception as e:
        print(f"[Notebook] Warning: Extra scrape failed for {url}: {e}")
    return None


def _build_metadata_header(item: dict, status_label: str) -> str:
    source = str(item.get("source") or "Unknown").strip()
    url = str(item.get("url") or "").strip()
    rank = item.get("rank")
    lines = [f"Status: {status_label}"]
    if rank is not None:
        lines.append(f"LLM Rank: #{rank}")
    lines.append(f"Source: {source}")
    if item.get("hn_points") is not None:
        hn = f"{item['hn_points']} points"
        if item.get("hn_comments") is not None:
            hn += f", {item['hn_comments']} comments"
        lines.append(f"Hacker News: {hn}")
    lines.append(f"Source URL: {url}")
    return "\n".join(lines)


async def _add_source_safe(client, notebook_id: str, title: str, content: str) -> bool:
    clean_title = title[:80]
    try:
        await client.sources.add_text(
            notebook_id=notebook_id,
            title=clean_title,
            content=content,
        )
        print(f"[Notebook] Added: {clean_title}")
        await asyncio.sleep(0.3)
        return True
    except Exception as e:
        print(f"[Notebook] Error adding '{clean_title}': {e}")
        return False


async def sync_to_gemini_notebook(
    articles: list,
    unselected: list | None = None,
    include_filtered: bool = True,
    scrape_all_unselected: bool = True,
):
    if not articles and not unselected:
        print("[Notebook] Nothing to sync.")
        return None

    today_str = datetime.now().strftime("%Y-%m-%d")
    notebook_title = f"AI Briefing - {today_str}"

    try:
        auth = _load_auth()
        if inspect.isawaitable(auth):
            auth = await auth

        async with NotebookLMClient(auth=auth) as client:
            notebook = await client.notebooks.create(title=notebook_title)
            print(f"[Notebook] Created daily notebook: {notebook_title}")

            counts = {"podcast": 0, "reserve": 0, "no_text": 0, "other": 0, "failed": 0}

            # 1. مقالات اصلی انتخاب‌شده برای پادکست
            for article in articles:
                raw_title = str(article.get("title") or "Untitled").strip()
                title = f"[Podcast] {raw_title}"
                content = (
                    f"Status: Included in podcast audio\n"
                    f"Source URL: {article.get('url', '')}\n\n"
                    f"{article.get('content', '')}"
                )
                if await _add_source_safe(client, notebook.id, title, content):
                    counts["podcast"] += 1
                else:
                    counts["failed"] += 1

            # 2. سایر نامزدها به‌صورت منابع مستقل و قابل‌تیک‌زدن
            if unselected:
                scrape_failed_items = sorted(
                    [x for x in unselected if x.get("status") == "scrape_failed"],
                    key=lambda x: x.get("rank") or 999,
                )
                reserve_items = sorted(
                    [x for x in unselected if x.get("status") in ("reserve", "reserve_fallback")],
                    key=lambda x: x.get("rank") or 999,
                )
                filtered_items = (
                    [x for x in unselected if x.get("status") == "filtered_out"]
                    if include_filtered
                    else []
                )

                # 2a. لینک‌هایی که در fetcher اسکرپشان ناموفق بوده (ذخیره اطلاعات پایه + خلاصه RSS)
                for item in scrape_failed_items:
                    raw_title = str(item.get("title") or "Untitled").strip()
                    rank_tag = f" #{item['rank']}" if item.get("rank") is not None else ""
                    title = f"[NoText{rank_tag}] {raw_title}"
                    summary = str(item.get("summary") or "").strip()
                    header = _build_metadata_header(item, "Ranked high but full text could not be scraped")
                    body = summary if summary else "No RSS summary available. Open the Source URL directly."
                    if await _add_source_safe(client, notebook.id, title, f"{header}\n\n{body}"):
                        counts["no_text"] += 1
                    else:
                        counts["failed"] += 1

                # 2b. رتبه‌های بعدی (reserve / reserve_fallback)
                for item in reserve_items:
                    raw_title = str(item.get("title") or "Untitled").strip()
                    rank_tag = f" #{item['rank']}" if item.get("rank") is not None else ""
                    full_text = _try_scrape_fulltext(item.get("url", "")) if scrape_all_unselected else None
                    if full_text:
                        title = f"[Reserve{rank_tag}] {raw_title}"
                        header = _build_metadata_header(item, "Reserve (not in podcast audio)")
                        content = f"{header}\n\n{full_text}"
                    else:
                        title = f"[Reserve-NoText{rank_tag}] {raw_title}"
                        summary = str(item.get("summary") or "").strip()
                        header = _build_metadata_header(item, "Reserve (full text unavailable)")
                        body = summary if summary else "No RSS summary available. Open the Source URL directly."
                        content = f"{header}\n\n{body}"

                    if await _add_source_safe(client, notebook.id, title, content):
                        counts["reserve"] += 1
                    else:
                        counts["failed"] += 1

                # 2c. سایر نامزدهای ردشده (filtered_out)
                for item in filtered_items:
                    raw_title = str(item.get("title") or "Untitled").strip()
                    full_text = _try_scrape_fulltext(item.get("url", "")) if scrape_all_unselected else None
                    if full_text:
                        title = f"[Other] {raw_title}"
                        header = _build_metadata_header(item, "Filtered out by LLM triage")
                        content = f"{header}\n\n{full_text}"
                    else:
                        title = f"[Other-NoText] {raw_title}"
                        summary = str(item.get("summary") or "").strip()
                        header = _build_metadata_header(item, "Filtered out (full text unavailable)")
                        body = summary if summary else "No RSS summary available. Open the Source URL directly."
                        content = f"{header}\n\n{body}"

                    if await _add_source_safe(client, notebook.id, title, content):
                        counts["other"] += 1
                    else:
                        counts["failed"] += 1

            print(f"[Notebook] Sync complete: {counts}")
            return notebook.id
    except Exception as e:
        print(f"[Notebook] Error syncing to NotebookLM: {type(e).__name__}")
        return None
