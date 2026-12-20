import asyncio
import html
from datetime import datetime, timezone
import requests

from config_loader import get_secret
from fetcher import fetch_recent_articles
from notebook_sync import sync_to_gemini_notebook
from podcast_maker import (
    generate_persian_script,
    create_podcast_audio,
    generate_glossary,
    format_glossary_messages,
)


def send_telegram_messages(messages: list[str], label: str = "Glossary"):
    token = get_secret("telegram", "bot_token", "TELEGRAM_BOT_TOKEN")
    chat_id = get_secret("telegram", "chat_id", "TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print(f"[Telegram] Warning: Missing bot token or chat ID; skipping {label}.")
        return

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    for idx, msg in enumerate(messages, start=1):
        try:
            response = requests.post(
                api_url,
                json={
                    "chat_id": chat_id,
                    "text": msg,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=20,
            )
            if response.status_code != 200:
                print(
                    f"[Telegram] Warning: sendMessage ({label} {idx}/{len(messages)}) "
                    f"returned {response.status_code}"
                )
            else:
                print(f"[Telegram] {label} message {idx}/{len(messages)} sent.")
        except Exception as e:
            print(f"[Telegram] Error sending {label} message {idx}/{len(messages)}: {e}")

def format_unselected_messages(
    unselected: list[dict],
    title: str | None = None,
    max_len: int = 3800,
) -> list[str]:
    if not unselected:
        return []

    now_utc = datetime.now(timezone.utc)
    date_str = datetime.now().strftime("%Y-%m-%d")

    scrape_failed_items = sorted(
        [x for x in unselected if x.get("status") == "scrape_failed"],
        key=lambda x: x.get("rank") or 999,
    )
    reserve_items = sorted(
        [x for x in unselected if x.get("status") in ("reserve", "reserve_fallback")],
        key=lambda x: x.get("rank") or 999,
    )
    other_items = [x for x in unselected if x.get("status") == "filtered_out"]

    source_priority = {
        "Hugging Face": 0,
        "OpenAI": 1,
        "Google AI Blog": 2,
        "Hacker News": 3,
        "The Verge": 4,
    }

    def _hn_velocity(item: dict) -> float:
        pts = item.get("hn_points") or 0
        pub = item.get("pub_date")
        if not pts or not pub:
            return 0.0
        age_hours = max(1.0, (now_utc - pub).total_seconds() / 3600.0)
        return pts / age_hours

    other_items.sort(
        key=lambda x: (
            source_priority.get(x.get("source", ""), 9),
            -_hn_velocity(x),
            -(x.get("hn_points") or 0),
            -(x["pub_date"].timestamp() if x.get("pub_date") else 0.0),
        )
    )

    header = f"<b>🗂 {html.escape(title or f'سایر نامزدهای امروز ({date_str}) — {len(unselected)} مقاله')}</b>\n\n"
    cont_header = f"<b>ادامه نامزدهای انتخاب‌نشده ({date_str}):</b>\n\n"

    def _format_item(item: dict) -> str:
        safe_title = html.escape(str(item.get("title", "Untitled")))
        safe_url = html.escape(str(item.get("url", "")), quote=True)
        safe_source = html.escape(str(item.get("source", "")))

        rank_prefix = f"[#{item['rank']}] " if item.get("rank") is not None else ""
        meta = [safe_source] if safe_source else []

        if item.get("hn_points") is not None:
            pts = item["hn_points"]
            cmts = item.get("hn_comments")
            pub = item.get("pub_date")
            hn_part = f"HN: {pts}"
            if cmts is not None:
                hn_part += f"/{cmts}c"
            if pub:
                age_h = max(1, int((now_utc - pub).total_seconds() // 3600))
                hn_part += f" ({age_h}h)"
            meta.append(hn_part)

        meta_str = f" — {' | '.join(meta)}" if meta else ""
        return f'• {rank_prefix}<a href="{safe_url}">{safe_title}</a>{meta_str}\n'

    sections = []
    if scrape_failed_items:
        sections.append((
            f"<b>۱. اولویت اول — متن اسکرپ نشد ({len(scrape_failed_items)} مورد):</b>\n",
            [_format_item(x) for x in scrape_failed_items],
        ))
    if reserve_items:
        has_fallback = all(x.get("status") == "reserve_fallback" for x in reserve_items)
        sec_title = (
            f"<b>۲. ذخیره / انتخاب‌نشده ({len(reserve_items)} مورد — fallback بدون LLM):</b>\n"
            if has_fallback
            else f"<b>۲. ذخیره / رتبه‌های بعدی LLM ({len(reserve_items)} مورد):</b>\n"
        )
        sections.append((sec_title, [_format_item(x) for x in reserve_items]))
    if other_items:
        sections.append((
            f"<b>۳. سایر نامزدهای ردشده ({len(other_items)} مورد):</b>\n",
            [_format_item(x) for x in other_items],
        ))

    messages = []
    current = header

    for sec_idx, (sec_title, lines) in enumerate(sections):
        prefix = "\n" if sec_idx > 0 and current not in (header, cont_header) else ""
        if (
            len(current) + len(prefix) + len(sec_title) + (len(lines[0]) if lines else 0) > max_len
            and current not in (header, cont_header)
        ):
            messages.append(current.rstrip())
            current = cont_header
            prefix = ""

        current += prefix + sec_title
        for line in lines:
            if len(current) + len(line) > max_len and current not in (header, cont_header):
                messages.append(current.rstrip())
                current = cont_header + sec_title + line
            else:
                current += line

    if current.strip() and current != header:
        messages.append(current.rstrip())

    return messages




def _build_audio_caption(
    articles: list,
    today_str: str,
    timestamps: dict | None = None,
    max_visible_len: int = 1000,
) -> str:
    timestamps = timestamps or {}
    header_html = f"🎙 <b>پادکست روزانه هوش مصنوعی ({today_str})</b>\n\n<b>سرفصل‌های امروز:</b>"
    header_visible = f"🎙 پادکست روزانه هوش مصنوعی ({today_str})\n\nسرفصل‌های امروز:"

    lines = [header_html]
    visible_len = len(header_visible)

    def _try_add(line_html: str, line_visible: str) -> bool:
        nonlocal visible_len
        if visible_len + 1 + len(line_visible) > max_visible_len:
            return False
        lines.append(line_html)
        visible_len += 1 + len(line_visible)
        return True

    if "intro" in timestamps:
        ts = timestamps["intro"]
        _try_add(f"{ts} مقدمه", f"{ts} مقدمه")

    for idx, a in enumerate(articles, start=1):
        raw_title = str(a.get("title", "Untitled"))
        safe_title = html.escape(raw_title)
        safe_url = html.escape(str(a.get("url", "")), quote=True)
        ts = timestamps.get(idx)
        if ts:
            line_html = f'{ts} <a href="{safe_url}">{safe_title}</a>'
            line_visible = f"{ts} {raw_title}"
        elif timestamps:
            line_html = f'— <a href="{safe_url}">{safe_title}</a> (تولید نشد)'
            line_visible = f"— {raw_title} (تولید نشد)"
        else:
            line_html = f'• <a href="{safe_url}">{safe_title}</a>'
            line_visible = f"• {raw_title}"

        if not _try_add(line_html, line_visible):
            break

    if "outro" in timestamps:
        ts = timestamps["outro"]
        _try_add(f"{ts} جمع‌بندی", f"{ts} جمع‌بندی")

    return "\n".join(lines)


def send_to_telegram(
    mp3_path: str,
    articles: list,
    timestamps: dict | None = None,
    duration_sec: int | None = None,
):
    bot_token = get_secret("telegram", "bot_token", "TELEGRAM_BOT_TOKEN")
    chat_id = get_secret("telegram", "chat_id", "TELEGRAM_CHAT_ID")
    today_str = datetime.now().strftime("%Y-%m-%d")

    caption = _build_audio_caption(articles, today_str, timestamps=timestamps)
    url = f"https://api.telegram.org/bot{bot_token}/sendAudio"

    data = {
        "chat_id": chat_id,
        "caption": caption,
        "parse_mode": "HTML",
        "title": f"AI Briefing FA ({today_str})",
        "performer": "Daily AI Podcast",
    }
    if duration_sec:
        data["duration"] = int(duration_sec)

    with open(mp3_path, "rb") as audio_file:
        response = requests.post(
            url,
            data=data,
            files={"audio": audio_file},
            timeout=120,
        )
    response.raise_for_status()
    print("[Telegram] Podcast delivered successfully!")


async def run_pipeline():
    print("1. Fetching recent AI articles...")
    articles, unselected = fetch_recent_articles(
        hours=36,
        max_articles=8, 
        return_unselected=True,
    )
    unselected_messages = format_unselected_messages(unselected)

    if not articles:
        print("No new articles selected today.")
        if unselected_messages:
            send_telegram_messages(unselected_messages, label="Unselected")
        return

    print("2. Syncing articles to daily Gemini Notebook...")
    await sync_to_gemini_notebook(articles)

    print("3. Generating Persian conversational script...")
    script = generate_persian_script(articles)

    print("3b. Generating technical glossary...")
    glossary = generate_glossary(script, articles=articles)
    glossary_messages = format_glossary_messages(glossary)

    today_str = datetime.now().strftime("%Y-%m-%d")
    output_mp3 = f"AI_Briefing_FA_{today_str}.mp3"

    print("4. Synthesizing two-speaker Persian audio...")
    timestamps, duration_sec = await create_podcast_audio(script, output_mp3)

    print("5. Sending to Telegram...")
    send_to_telegram(output_mp3, articles, timestamps=timestamps, duration_sec=duration_sec)

    if glossary_messages:
        send_telegram_messages(glossary_messages, label="Glossary")

    if unselected_messages:
        send_telegram_messages(unselected_messages, label="Unselected")



if __name__ == "__main__":
    asyncio.run(run_pipeline())
