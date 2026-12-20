import html
import json
import os
import random
import re
import tempfile
import time
from datetime import datetime
import edge_tts
from pydub import AudioSegment
from google import genai
from google.genai import types
from config_loader import get_secret

VOICE_ARASH = "fa-IR-FaridNeural"
VOICE_SARA = "fa-IR-DilaraNeural"
GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODELS = []  # در صورت نیاز می‌توانید مدل پشتیبان فعال روی کلیدتان را اینجا اضافه کنید

PRONUNCIATION_RULES = """
قوانین بسیار مهم برای خوانایی درست توسط موتور صوتی فارسی (TTS):
- هیچ کلمه یا حرف انگلیسی (حروف لاتین A-Z) در متن "text" ننویس.
- اصطلاحات تخصصی را ترجمه نکن (مثلاً نگو «پنجره زمینه» یا «جریان کار عاملی»)، بلکه دقیقاً تلفظ انگلیسی آن‌ها را با حروف فارسی بنویس.
- برای مخفف‌ها، تلفظ هر حرف را با فاصله بنویس تا درست خوانده شوند:
  LLM -> اِل اِل اِم
  AI -> اِی آی
  API -> ای پی آی
  GPU -> جی پی یو
  RAG -> رَگ
  RLHF -> آر اِل اِچ اِف
  MCP -> اِم سی پی
  SDK -> اِس دی کی
  NLP -> اِن اِل پی
  VRAM -> وی رَم
- نمونه آوانویسی صحیح اصطلاحات رایج:
  Fine-tuning -> فاین تیونینگ
  Inference -> اینفِرِنس
  Context Window -> کانتِکست ویندو
  Agentic Workflow -> اِیجِنتیک وُرک فلو
  Open-weights -> اوپِن وِیتس
  Benchmark -> بِنچمارک
  Embeddings -> اِمبِدینگز
  Token -> توکِن
  Latency -> لِیتِنسی
  Hallucination -> هَلوسینِیشِن
  Reasoning -> ریزِنینگ
  Prompt -> پرامپت
- اعراب (فتحه‌/کسره/ضمه) را خیلی کم و فقط روی حروف مبهم بگذار تا موتور صوتی گیج نشود.
- در کنار هر اصطلاح تخصصی سنگین که اولین بار می‌آید، اگر لازم است داخل همان گفتگو خیلی کوتاه و طبیعی اشاره کن منظورش چیست تا شنونده راحت پیگیری کند.
"""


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


def _normalize_speaker(speaker: str) -> str:
    s = str(speaker or "").strip().lower()
    if s in ("arash", "آرش"):
        return "Arash"
    if s in ("sara", "سارا"):
        return "Sara"
    return "Arash"


def _parse_json_dialogue(raw_text: str) -> list:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)

    data = json.loads(text)
    if isinstance(data, dict):
        for value in data.values():
            if isinstance(value, list):
                data = value
                break

    if not isinstance(data, list):
        return []

    cleaned = []
    for item in data:
        if isinstance(item, dict) and str(item.get("text", "")).strip():
            line_text = str(item["text"]).strip()
            latin_hits = re.findall(r"[A-Za-z]{2,}", line_text)
            if latin_hits:
                print(f"[Podcast] Warning: Latin terms left for TTS: {set(latin_hits)}")
            cleaned.append({
                "speaker": _normalize_speaker(item.get("speaker")),
                "text": line_text,
            })
    return cleaned


def _generate_segment(client, prompt: str, label: str, retries: int = 4) -> list:
    models_to_try = [GEMINI_MODEL] + [m for m in FALLBACK_MODELS if m != GEMINI_MODEL]

    for model_name in models_to_try:
        for attempt in range(retries):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.65,
                    ),
                )
                turns = _parse_json_dialogue(response.text)
                if turns:
                    words = sum(len(t["text"].split()) for t in turns)
                    print(f"[Podcast] {label} [{model_name}]: {len(turns)} turns (~{words} words)")
                    return turns
                print(f"[Podcast] Warning: Empty dialogue for {label} [{model_name}] (attempt {attempt + 1}/{retries})")
            except Exception as e:
                print(f"[Podcast] Error generating {label} [{model_name}] (attempt {attempt + 1}/{retries}): {e}")
                if attempt < retries - 1:
                    if _is_transient_error(e):
                        wait_sec = min(45, 5 * (2 ** attempt)) + random.uniform(0, 2)
                        print(f"[Podcast] Temporary error; waiting {wait_sec:.1f}s before retry...")
                        time.sleep(wait_sec)
                    else:
                        time.sleep(3)
                    continue
                break

            if attempt < retries - 1:
                time.sleep(3)

    return []


def _format_timestamp(ms: int) -> str:
    total_seconds = max(0, int(ms // 1000))
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def _tag_section(turns: list, section) -> list:
    return [{**t, "section": section} for t in turns]


def generate_persian_script(articles: list) -> list:
    if not articles:
        return []

    api_key = get_secret("gemini", "api_key", "GEMINI_API_KEY")
    client = genai.Client(api_key=api_key)

    titles_list = "\n".join(f"{i}. {a['title']}" for i, a in enumerate(articles, start=1))

    # 1. مقدمه کوتاه
    intro_prompt = f"""
تو تهیه‌کننده یک پادکست تخصصی هوش مصنوعی برای مهندسان نرم‌افزار و AI هستی.
یک مقدمه کوتاه و جذاب (۳ تا ۴ نوبت دیالوگ) به فارسی محاوره‌ای تهرانی روان بین «آرش» ("Arash") و «سارا» ("Sara") بنویس و سریع اشاره کن که امروز این {len(articles)} موضوع را بررسی می‌کنیم:
{titles_list}

قوانین:
- وارد سلام و احوالپرسی طولانی نشو.
{PRONUNCIATION_RULES}
- خروجی فقط یک آرایه JSON معتبر با کلیدهای "speaker" (دقیقاً "Arash" یا "Sara") و "text" باشد.
"""
    intro_turns = _generate_segment(client, intro_prompt, "Intro")
    time.sleep(3)

    # 2. تولید هر مقاله (دور اول)
    article_turns = {}
    failed_articles = []

    for idx, article in enumerate(articles, start=1):
        if idx == 1:
            transition_rule = "بلافاصله بعد از مقدمه، مستقیم برو سر اصل مطلب این خبر."
        else:
            prev_title = articles[idx - 2]["title"]
            transition_rule = f'با یک پل کوتاه و طبیعی از بحث قبلی («{prev_title}») وارد این خبر شو.'

        seg_prompt = f"""
تو تهیه‌کننده یک پادکست تخصصی هوش مصنوعی برای مهندسان نرم‌افزار و AI هستی.
این بخش مربوط به خبر شماره {idx} از {len(articles)} خبر امروز است.

Title: {article['title']}
URL: {article['url']}
Content:
{article['content'][:10000]}

یک گفتگوی دو نفره جذاب، عمیق و کاملاً محاوره‌ای (فارسی تهرانی استاندارد و روان، نه کتابی) بین "Arash" و "Sara" فقط درباره همین خبر بنویس:
1. {transition_rule}
2. بدون سلام و احوالپرسی دوباره و بدون خداحافظی (چون وسط پادکست هستیم).
3. بین ۸ تا ۱۲ نوبت دیالوگ رفت‌وبرگشت بنویس (در مجموع حدود ۳۵۰ تا ۴۵۰ کلمه).
4. فقط نکات اصلی، چالش‌های فنی و اهمیت مهندسی همین خبر را دقیق و پویا بررسی کن؛ سارا و آرش حرف هم را تکمیل کنند، سوال بپرسند و تحلیل کنند.
{PRONUNCIATION_RULES}
5. خروجی فقط یک آرایه JSON معتبر باشد با کلیدهای "speaker" (دقیقاً "Arash" یا "Sara") و "text".
"""
        label = f"Article {idx}/{len(articles)} ({article['title'][:45]})"
        turns = _generate_segment(client, seg_prompt, label)
        article_turns[idx] = turns
        if not turns:
            failed_articles.append((idx, seg_prompt, label))
        time.sleep(3)

    # 2b. دور دوم فقط برای مقالاتی که به دلیل 503 یا خطای موقت جا مانده‌اند
    if failed_articles:
        print(f"[Podcast] Cooling down 20s before retry pass for {len(failed_articles)} failed article(s)...")
        time.sleep(20)
        for idx, seg_prompt, label in failed_articles:
            article_turns[idx] = _generate_segment(client, seg_prompt, f"{label} [Retry Pass]", retries=4)
            time.sleep(3)

    # 3. جمع‌بندی پایانی
    outro_prompt = f"""
یک جمع‌بندی و خداحافظی کوتاه (۲ تا ۴ نوبت دیالوگ) به فارسی محاوره‌ای تهرانی روان بین "Arash" و "Sara" برای پایان اپیزود امروز بنویس که یک‌خطی به این موضوعات اشاره کند:
{titles_list}

{PRONUNCIATION_RULES}
خروجی فقط یک آرایه JSON معتبر با کلیدهای "speaker" (دقیقاً "Arash" یا "Sara") و "text" باشد.
"""
    outro_turns = _generate_segment(client, outro_prompt, "Outro")

    # چسباندن بخش‌ها به ترتیب اصلی
    script = []
    if intro_turns:
        script.extend(_tag_section(intro_turns, "intro"))
    succeeded_count = 0
    for idx in range(1, len(articles) + 1):
        turns = article_turns.get(idx, [])
        if turns:
            succeeded_count += 1
            script.extend(_tag_section(turns, idx))
    if outro_turns:
        script.extend(_tag_section(outro_turns, "outro"))

    total_words = sum(len(t["text"].split()) for t in script)
    print(f"[Podcast] Script complete: {succeeded_count}/{len(articles)} articles, {len(script)} turns (~{total_words} words)")
    return script


async def _synthesize_line(text: str, voice: str, filename: str):
    # سرعت عادی (+0%) برای وضوح بهتر اصطلاحات تخصصی
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(filename)


async def create_podcast_audio(script: list, output_mp3_path: str) -> tuple[dict, int]:
    if not script:
        raise ValueError("Script is empty; cannot generate podcast audio.")

    combined_audio = AudioSegment.empty()
    pause = AudioSegment.silent(duration=350)  # ۳۵۰ میلی‌ثانیه مکث طبیعی بین دیالوگ‌ها
    section_starts_ms = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        for idx, line in enumerate(script):
            speaker = _normalize_speaker(line.get("speaker", "Arash"))
            text = str(line.get("text", "")).strip()
            if not text:
                continue

            voice = VOICE_ARASH if speaker == "Arash" else VOICE_SARA
            temp_file = os.path.join(tmpdir, f"temp_line_{idx}.mp3")

            synthesized = False
            for attempt in range(2):
                try:
                    await _synthesize_line(text, voice, temp_file)
                    synthesized = True
                    break
                except Exception as e:
                    print(f"[Podcast] TTS error on line {idx} (attempt {attempt + 1}/2): {e}")

            if not synthesized or not os.path.exists(temp_file):
                continue

            section = line.get("section")
            if section is not None and section not in section_starts_ms:
                section_starts_ms[section] = len(combined_audio)

            segment = AudioSegment.from_mp3(temp_file)
            combined_audio += segment + pause

    if len(combined_audio) == 0:
        raise RuntimeError("No audio segments were synthesized.")

    parent_dir = os.path.dirname(output_mp3_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    combined_audio.export(output_mp3_path, format="mp3", bitrate="128k")
    total_sec = int(len(combined_audio) / 1000)
    print(f"[Podcast] Saved final audio to {output_mp3_path} ({total_sec // 60}m {total_sec % 60}s)")

    timestamps = {sec: _format_timestamp(ms) for sec, ms in section_starts_ms.items()}
    if timestamps:
        print(f"[Podcast] Timestamps: {timestamps}")
    return timestamps, total_sec


def generate_glossary(
    script: list,
    articles: list | None = None,
    max_terms: int = 18,
) -> list:
    if not script:
        return []

    script_text = "\n".join(
        str(t.get("text", "")).strip()
        for t in script
        if isinstance(t, dict) and str(t.get("text", "")).strip()
    )
    if not script_text:
        return []

    articles_ref = ""
    if articles:
        articles_ref = "\n\n---\n\n".join(
            f"Title: {a.get('title', '')}\n{a.get('content', '')[:3000]}"
            for a in articles
        )

    prompt = f"""
بر اساس متن پادکست فارسی زیر، مهم‌ترین اصطلاحات و مخفف‌های تخصصی هوش مصنوعی و مهندسی نرم‌افزار را که **واقعاً در این پادکست به کار رفته‌اند** استخراج کن (حداکثر {max_terms} مورد).

قوانین:
1. اصطلاحات را به همان ترتیبی مرتب کن که در متن پادکست ظاهر می‌شوند و موارد تکراری را حذف کن.
2. فقط اصطلاحات فنی مفید برای یادگیری را انتخاب کن (واژه‌های عمومی مثل اینترنت، برنامه، سیستم یا پروژه را نیاور).
3. اگر متن مقالات مرجع داده شده، املای دقیق انگلیسی اصطلاحات را از روی آن راستی‌آزمایی کن؛ اما اصطلاحی را که در متن پادکست نیامده اضافه نکن.
4. در فیلد "transliteration" دقیقاً همان آوانویسی فارسی را بنویس که داخل پادکست استفاده شده است.
5. در فیلد "definition" یک توضیح فارسی کوتاه، دقیق و مهندسی (حداکثر یک جمله) بنویس.
6. خروجی فقط یک آرایه JSON معتبر با کلیدهای "term"، "transliteration" و "definition" باشد.

متن پادکست:
{script_text[:30000]}
"""
    if articles_ref:
        prompt += f"""
متن اصلی مقالات (فقط برای راستی‌آزمایی املای انگلیسی):
{articles_ref[:15000]}
"""

    try:
        api_key = get_secret("gemini", "api_key", "GEMINI_API_KEY")
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )

        raw = (response.text or "").strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)

        data = json.loads(raw)
        if isinstance(data, dict):
            for value in data.values():
                if isinstance(value, list):
                    data = value
                    break

        if not isinstance(data, list):
            return []

        glossary = []
        seen = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            term = str(item.get("term", "")).strip()
            translit = str(item.get("transliteration", "")).strip()
            definition = str(item.get("definition", "")).strip()
            key = term.lower()
            if term and definition and key not in seen:
                seen.add(key)
                glossary.append({
                    "term": term,
                    "transliteration": translit,
                    "definition": definition,
                })

        print(f"[Podcast] Generated glossary with {len(glossary)} terms.")
        return glossary[:max_terms]
    except Exception as e:
        print(f"[Podcast] Warning: Failed to generate glossary: {e}")
        return []


def format_glossary_messages(
    glossary: list,
    title: str | None = None,
    max_len: int = 3900,
) -> list[str]:
    if not glossary:
        return []

    date_str = datetime.now().strftime("%Y-%m-%d")
    header = f"<b>📚 {html.escape(title or f'واژه‌نامه تخصصی اپیزود {date_str}')}</b>\n\n"

    messages = []
    current = header
    for idx, item in enumerate(glossary, start=1):
        term = html.escape(item["term"])
        translit = html.escape(item.get("transliteration", ""))
        definition = html.escape(item["definition"])

        lines = [f"<b>{idx}.</b> <code>{term}</code>"]
        if translit:
            lines.append(f"تلفظ: {translit}")
        lines.append(definition)
        block = "\n".join(lines) + "\n\n"

        if len(current) + len(block) > max_len and current != header:
            messages.append(current.rstrip())
            current = f"<b>ادامه واژه‌نامه ({date_str}):</b>\n\n" + block
        else:
            current += block

    if current.strip():
        messages.append(current.rstrip())
    return messages
