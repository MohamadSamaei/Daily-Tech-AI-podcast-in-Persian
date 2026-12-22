## Pipeline Architecture

```mermaid
flowchart TD
    subgraph Trigger["1. Trigger & Environment (GitHub Actions)"]
        T1(["Schedule: 04:30 UTC Daily<br/>cron: 30 4 * * *"])
        T2(["Manual Trigger<br/>workflow_dispatch"])
        ENV["ubuntu-latest · Python 3.11<br/>ffmpeg · requirements.txt<br/>4 GitHub Secrets"]
        T1 --> ENV
        T2 --> ENV
    end

    subgraph Fetch["2. Ingestion & Triage (fetcher.py)"]
        RSS["RSS Feeds & Hacker News<br/>OpenAI · Google AI · Hugging Face<br/>The Verge · hnrss.org"]
        ALG["Algolia HN Fallback<br/>(if hnrss.org fails)"]
        LLM["Gemini LLM Triage<br/>Semantic Ranking & Filtering"]
        SCRAPE["trafilatura Scraper<br/>Full-text up to max_articles"]
        RSS -.->|"on error"| ALG
        RSS --> LLM
        ALG --> LLM
        LLM --> SCRAPE
    end

    subgraph Notebook["3. Knowledge Archive (src/notebook_sync.py)"]
        NB_SCRAPE["Extra Full-Text Scrape<br/>(reserve & filtered items)"]
        NB_SYNC["Create Daily Notebook<br/>AI Briefing - YYYY-MM-DD<br/>(non-blocking try/except)"]
        NB_SOURCES["Selectable Individual Sources<br/>[Podcast] · [Reserve #N]<br/>[NoText #N] · [Other]"]
        NB_SCRAPE --> NB_SYNC
        NB_SYNC --> NB_SOURCES
    end

    subgraph Podcast["4. Audio Generation (podcast_maker.py)"]
        SCRIPT["Gemini Script Generator<br/>Persian Briefing + Glossary"]
        TTS["edge-tts Synthesis<br/>Text-to-Speech"]
        MIX["pydub + ffmpeg<br/>MP3 Mix & Timestamps"]
        SCRIPT --> TTS
        TTS --> MIX
    end

    subgraph Delivery["5. Telegram Delivery (src/main.py)"]
        TG_AUDIO["MP3 Audio Podcast<br/>Timestamps & Glossary"]
        TG_LIST["Unselected Candidates List<br/>1. Scrape-Failed · 2. Reserve · 3. Filtered-Out"]
    end

    ENV -->|"python src/main.py"| RSS
    SCRAPE -->|"selected articles"| NB_SYNC
    SCRAPE -->|"unselected candidates"| NB_SCRAPE
    SCRAPE -->|"selected articles"| SCRIPT
    SCRAPE -->|"unselected candidates"| TG_LIST
    MIX --> TG_AUDIO
```
