"""
AI Weekly Digest — V7 (Standalone, AI-enhanced)

Completely self-contained — no dependency on V5 or V6.
Produces the same HTML output as V6:
  - At a Glance: 4 AI-generated cards
  - Full Stories: Telecom & Industry Watch, AI Industry Updates,
                  AI Infrastructure & Investment, Policy & Geopolitics

Article fetching uses Claude web search (bypasses corporate SSL).
Two Claude API calls per run: section insights + all article summaries.

Setup:
  pip install anthropic httpx
  $env:ANTHROPIC_API_KEY = "sk-ant-..."  (PowerShell)
  export ANTHROPIC_API_KEY=sk-ant-...    (Mac/Linux)
"""

import argparse
import hashlib
import html as _html_lib
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import anthropic
import httpx


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_OUTPUT = "site/outlook/latest-v7.html"
DEFAULT_PUBLISH_FILENAME = "latest-v7.html"
ARCHIVE_DIR_NAME = "archive"
TLDR_AI_RSS = "https://tldr.tech/api/rss/ai"
EMAIL_MAX_TLDR_ITEMS = 5
EMAIL_MAX_SECTION_ITEMS = 3
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
)
DEFAULT_PUBLISH_DIR = (
    Path.home()
    / "Singtel"
    / "Group AI Office - 16. AI Weekly Digest"
    / "outlook"
)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class FeedItem:
    title: str
    link: str
    published: date
    summary: str = ""
    source: str = ""
    source_url: str = ""
    score: int = 0


@dataclass
class SourceScan:
    text: str
    url: str
    status: str


@dataclass
class SectionConfig:
    title: str
    max_items: int = 4
    queries: Sequence[str] = field(default_factory=tuple)
    include_terms: Sequence[str] = field(default_factory=tuple)
    require_geo_terms: Sequence[str] = field(default_factory=tuple)
    carryover_queries: Sequence[str] = field(default_factory=tuple)
    carryover_days: int = 0


SECTION_CONFIGS: Tuple[SectionConfig, ...] = (
    SectionConfig(title="1. Enterprise AI Adoption and Ecosystem Shifts", max_items=4),
    SectionConfig(title="2. AI Infrastructure, Cost, and Investment Trends", max_items=5),
    SectionConfig(title="3. AI Use Cases and Monetisation in Telecom", max_items=4),
    SectionConfig(title="4. Policy, Geopolitics, and Regional Readiness", max_items=4),
)

# Render order: Telecom first, then Enterprise, Infrastructure, Policy
_RENDER_CONFIGS: Tuple[SectionConfig, ...] = (
    SECTION_CONFIGS[2],
    SECTION_CONFIGS[0],
    SECTION_CONFIGS[1],
    SECTION_CONFIGS[3],
)


# ---------------------------------------------------------------------------
# Section classifiers
# ---------------------------------------------------------------------------

def section_theme(title: str) -> str:
    lowered = title.lower()
    if "enterprise ai adoption" in lowered:
        return "enterprise"
    if "infrastructure" in lowered:
        return "infrastructure"
    if "telecom" in lowered:
        return "telecom"
    if "policy" in lowered or "geopolitics" in lowered:
        return "policy"
    return "general"


def is_enterprise_section(title: str) -> bool:
    return section_theme(title) == "enterprise"


def is_infrastructure_section(title: str) -> bool:
    return section_theme(title) == "infrastructure"


def is_telecom_section(title: str) -> bool:
    return section_theme(title) == "telecom"


def is_policy_section(title: str) -> bool:
    return section_theme(title) == "policy"


# ---------------------------------------------------------------------------
# V6 section keys, display names, and module-level caches
# ---------------------------------------------------------------------------

_ENT  = "Enterprise AI Adoption and Ecosystem Shifts"
_INFRA = "AI Infrastructure, Cost, and Investment Trends"
_TELCO = "Telecom AI Use Cases and Monetisation"
_POL  = "Policy, Geopolitics, and Regional Readiness"

_SECTION_DISPLAY_NAMES = {
    "1. Enterprise AI Adoption and Ecosystem Shifts": "AI Industry Updates",
    "2. AI Infrastructure, Cost, and Investment Trends": "AI Infrastructure & Investment",
    "3. AI Use Cases and Monetisation in Telecom": "Telecom & Industry Watch",
    "4. Policy, Geopolitics, and Regional Readiness": "Policy & Geopolitics",
}

def _section_key(title: str) -> Optional[str]:
    if is_enterprise_section(title):
        return _ENT
    if is_infrastructure_section(title):
        return _INFRA
    if is_telecom_section(title):
        return _TELCO
    if is_policy_section(title):
        return _POL
    return None


# Module-level caches — reset each run
_section_insights: dict = {}
_article_summaries: dict = {}
_competitor_moves: list = []


# ---------------------------------------------------------------------------
# Date / string utilities
# ---------------------------------------------------------------------------

def rolling_seven_day_window(today: Optional[date] = None) -> Tuple[date, date]:
    today = today or date.today()
    return today - timedelta(days=6), today


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def format_date(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def fix_mojibake(value: str) -> str:
    # Common UTF-8 bytes decoded as Windows-1252 / latin-1
    replacements = [
        ("â€™", "'"),   # â€™ → '
        ("â€œ", '"'),   # â€œ → "
        ("â€", '"'),   # â€ → "
        ("â€", "-"),   # â€" → -
        ("â€", "-"),   # â€" → -
        ("ƒ?Ts", "'s"),
        ("ƒ?T", "'"),
        ('ƒ?"', "-"),
        ("ƒ?~", '"'),
        ("ƒ?o", '"'),
        ("ƒ?", ""),
    ]
    for bad, good in replacements:
        value = value.replace(bad, good)
    return value


def normalize_title(title: str) -> str:
    title = re.sub(r"[^a-z0-9]+", " ", title.lower())
    return " ".join(title.split())[:120]


def story_signature(item: FeedItem) -> str:
    text = f"{item.title} {item.summary}".lower()
    signatures = [
        (("coding agent", "credential"), "ai-coding-agent-credentials"),
        (("coding agents", "credentials"), "ai-coding-agent-credentials"),
        (("openai", "aws"), "openai-aws"),
        (("openai", "bedrock"), "openai-aws"),
        (("apple", "siri", "lawsuit"), "apple-siri-ai-claims-lawsuit"),
        (("apple", "siri", "settlement"), "apple-siri-ai-claims-lawsuit"),
        (("apple intelligence", "siri"), "apple-siri-ai-claims-lawsuit"),
        (("siri", "ai claims"), "apple-siri-ai-claims-lawsuit"),
        (("ai features", "lawsuit"), "ai-product-claims-lawsuit"),
        (("ai claims", "false advertising"), "ai-product-claims-lawsuit"),
        (("pentagon", "classified"), "pentagon-classified-ai"),
        (("pentagon", "military"), "pentagon-classified-ai"),
        (("deepseek", "huawei"), "deepseek-huawei-chips"),
        (("google", "tpu"), "google-tpu"),
        (("samsung", "profit"), "samsung-ai-memory"),
        (("samsung", "memory"), "samsung-ai-memory"),
        (("sk telecom", "vietnam", "ai ecosystem"), "sk-telecom-vietnam-ai-ecosystem"),
        (("sk group", "vietnam", "ai ecosystem"), "sk-telecom-vietnam-ai-ecosystem"),
        (("sk telecom", "ai ecosystem"), "sk-telecom-ai-ecosystem"),
        (("sk group", "ai ecosystem"), "sk-telecom-ai-ecosystem"),
        (("singapore", "ai adoption"), "singapore-ai-adoption"),
        (("singapore", "data center"), "singapore-data-center"),
    ]
    for terms, sig in signatures:
        if all(term in text for term in terms):
            return sig
    return normalize_title(item.title)


def ensure_sentence(text: str) -> str:
    """Don't append trailing period to HTML content (ends with >)."""
    if text.rstrip().endswith(">"):
        return text
    text = " ".join(fix_mojibake(text).split()).strip()
    if not text:
        return ""
    return text if text[-1] in ".!?" else text + "."


# ---------------------------------------------------------------------------
# HTML / text utilities
# ---------------------------------------------------------------------------

def escape(value: str) -> str:
    return _html_lib.escape(value, quote=False)


def escape_attr(value: str) -> str:
    return _html_lib.escape(value, quote=True)


def strip_cdata(text: str) -> str:
    return text.replace("<![CDATA[", "").replace("]]>", "")


def strip_html(text: str) -> str:
    text = _html_lib.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    return text


def first_sentence(text: str) -> str:
    placeholders = {"U.S.": "US_ABBR", "U.K.": "UK_ABBR", "U.N.": "UN_ABBR",
                    "E.U.": "EU_ABBR", "A.I.": "AI_ABBR"}
    protected = text
    for abbr, ph in placeholders.items():
        protected = protected.replace(abbr, ph)
    match = re.search(r"(.+?[.!?])(?:\s|$)", protected)
    sentence = match.group(1).strip() if match else protected.strip()
    for abbr, ph in placeholders.items():
        sentence = sentence.replace(ph, abbr)
    return sentence


def is_low_signal_summary(text: str) -> bool:
    clean = re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()
    if not clean:
        return True
    if clean in {"u s", "us", "u k", "uk", "e u", "eu", "ai", "a i"}:
        return True
    if len(clean) < 45 or len(clean.split()) < 6:
        return True
    return False


def clean_summary_text(text: str, max_chars: int = 260) -> str:
    text = fix_mojibake(strip_html(strip_cdata(text)))
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^.*? - ", "", text, count=1) if len(text) > 120 else text
    if not text:
        return ""
    sentence = first_sentence(text)
    if is_low_signal_summary(sentence):
        return ""
    if len(sentence) > max_chars:
        sentence = sentence[: max_chars - 1].rsplit(" ", 1)[0] + "."
    return sentence


def clean_news_title(title: str, source: str = "") -> str:
    title = fix_mojibake(strip_cdata(title).strip())
    if source and title.endswith(f" - {source}"):
        title = title[: -(len(source) + 3)].strip()
    return " ".join(title.split())


def is_google_news_url(url: str) -> bool:
    try:
        return urllib.parse.urlparse(url).netloc.lower().endswith("news.google.com")
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Feed parsing
# ---------------------------------------------------------------------------

def text_or_empty(element: Optional[ET.Element]) -> str:
    if element is None or element.text is None:
        return ""
    return element.text.strip()


def parse_feed_date(value: str) -> Optional[date]:
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.date()
    except (TypeError, ValueError, IndexError):
        return None


def in_window(item: FeedItem, start: date, end: date) -> bool:
    return start <= item.published <= end


def parse_rss_items(xml_bytes: bytes) -> List[FeedItem]:
    root = ET.fromstring(xml_bytes)
    items: List[FeedItem] = []
    for item in root.findall(".//item"):
        title = text_or_empty(item.find("title"))
        link = text_or_empty(item.find("link"))
        pub_date = text_or_empty(item.find("pubDate"))
        description = text_or_empty(item.find("description"))
        source_node = item.find("source")
        source = text_or_empty(source_node)
        source_url = source_node.attrib.get("url", "").strip() if source_node is not None else ""
        if not title or not link or not pub_date:
            continue
        parsed = parse_feed_date(pub_date)
        if not parsed:
            continue
        items.append(FeedItem(
            title=clean_news_title(title, source),
            link=link.strip(),
            published=parsed,
            summary=clean_summary_text(description),
            source=source.strip(),
            source_url=source_url,
        ))
    return items


def fetch_url_with_final_url(url: str, timeout: int = 20) -> Tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(), response.geturl()


def fetch_url(url: str, timeout: int = 20) -> bytes:
    data, _ = fetch_url_with_final_url(url, timeout=timeout)
    return data


def fetch_tldr_items(start: date, end: date) -> List[FeedItem]:
    xml = fetch_url(TLDR_AI_RSS)
    return [item for item in parse_rss_items(xml) if in_window(item, start, end)]


# ---------------------------------------------------------------------------
# Item utilities
# ---------------------------------------------------------------------------

def dedupe_items(items: Iterable[FeedItem]) -> List[FeedItem]:
    seen: set = set()
    seen_story: set = set()
    result: List[FeedItem] = []
    for item in items:
        key = normalize_title(item.title)
        story_key = story_signature(item)
        if key in seen or story_key in seen_story:
            continue
        seen.add(key)
        seen_story.add(story_key)
        result.append(item)
    return result


def is_summary_just_title(item: FeedItem) -> bool:
    if not item.summary:
        return True
    return normalize_title(item.summary).startswith(normalize_title(item.title)[:70])


def item_source_host(item: FeedItem) -> str:
    for url in (item.source_url, item.link):
        try:
            host = urllib.parse.urlparse(url).netloc.lower()
            if host.startswith("www."):
                host = host[4:]
        except ValueError:
            host = ""
        if host:
            return host
    return item.source.lower()


def publisher_name(item: FeedItem, article_link: str = "") -> str:
    def tidy(raw: str) -> str:
        cleaned = fix_mojibake(raw).strip()
        lookup = cleaned.lower()
        mappings = {
            "ibtimes.sg": "IBTimes Singapore",
            "bloomberg.com": "Bloomberg",
            "inc.com": "Inc.",
            "indiatimes": "ET Enterprise AI",
            "cxodigitalpulse": "CXO Digital Pulse",
        }
        for needle, label in mappings.items():
            if needle in lookup:
                return label
        return cleaned

    if item.source:
        return tidy(item.source)
    source_url = item.source_url or article_link or item.link
    try:
        host = urllib.parse.urlparse(source_url).netloc.lower()
    except ValueError:
        return "Publisher not listed"
    host = host.removeprefix("www.")
    if not host:
        return "Publisher not listed"
    return tidy(host)


# ---------------------------------------------------------------------------
# Section metadata
# ---------------------------------------------------------------------------

def section_id(title: str) -> str:
    if is_enterprise_section(title):
        return "enterprise-ai-adoption"
    if is_infrastructure_section(title):
        return "ai-infrastructure-investment"
    if is_telecom_section(title):
        return "telecom-ai-monetisation"
    if is_policy_section(title):
        return "policy-geopolitics-regional-readiness"
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def article_detail_id(section_title: str, item: FeedItem) -> str:
    prefix = (
        "e" if is_enterprise_section(section_title) else
        "i" if is_infrastructure_section(section_title) else
        "t" if is_telecom_section(section_title) else
        "p" if is_policy_section(section_title) else "n"
    )
    key = f"{section_id(section_title)}|{story_signature(item)}|{normalize_title(item.title)}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
    return f"a{prefix}{digest}"


# ---------------------------------------------------------------------------
# Archive / publish paths
# ---------------------------------------------------------------------------

def archive_output_name(generated_on: date) -> str:
    return f"ai-weekly-digest-v7-{generated_on.isoformat()}.html"


def archive_output_path(output: Path, generated_on: date) -> Path:
    return output.parent / ARCHIVE_DIR_NAME / str(generated_on.year) / archive_output_name(generated_on)


def publish_archive_path(generated_on: date) -> Path:
    return DEFAULT_PUBLISH_DIR / ARCHIVE_DIR_NAME / str(generated_on.year) / archive_output_name(generated_on)


# ---------------------------------------------------------------------------
# Claude API client
# ---------------------------------------------------------------------------

def _client() -> anthropic.Anthropic:
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        print(
            "ERROR: ANTHROPIC_API_KEY is not set.\n"
            "  PowerShell: $env:ANTHROPIC_API_KEY = \"sk-ant-...\"\n"
            "  Mac/Linux:  export ANTHROPIC_API_KEY=sk-ant-...",
            file=sys.stderr,
        )
        sys.exit(1)
    ssl_context = ssl.create_default_context()
    ssl_context.load_default_certs()
    http_client = httpx.Client(verify=ssl_context)
    return anthropic.Anthropic(api_key=key, http_client=http_client)


def _strip_json_fence(text: str) -> str:
    if "```" in text:
        for part in text.split("```"):
            s = part.strip()
            if s.startswith("json"):
                s = s[4:].strip()
            if s.startswith("{") or s.startswith("["):
                return s
    text = text.strip()
    if text.startswith("[") or text.startswith("{"):
        return text
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        return text[start:end + 1]
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start:end + 1]
    return text


# ---------------------------------------------------------------------------
# Web-search article fetching
# ---------------------------------------------------------------------------

def _fetch_all_sections_via_web_search(start: date, end: date, tldr_hints: list = None) -> dict:
    date_range = f"{start.strftime('%B %d')} to {end.strftime('%B %d, %Y')}"
    sections = [
        (
            "1. Enterprise AI Adoption and Ecosystem Shifts",
            "new AI model releases, AI product launches, OpenAI Anthropic Google Meta Microsoft "
            "announcements, AI agents and frameworks, major AI contracts and deals. "
            "Include APAC and Southeast Asia developments where available.",
            "therundown.ai, venturebeat.com, techcrunch.com, "
            "the-decoder.com, technologyreview.com, axios.com, wired.com",
        ),
        (
            "2. AI Infrastructure, Cost, and Investment Trends",
            "GPU chip announcements, data centre investments, cloud AI capacity deals, "
            "AI compute funding rounds, hyperscaler AI capex, Nvidia AMD Intel. "
            "Prioritise Asia-Pacific data centre investments and APAC compute infrastructure news.",
            "semianalysis.com, venturebeat.com, techcrunch.com, the-decoder.com, "
            "technologyreview.com, axios.com, datacenterknowledge.com",
        ),
        (
            "3. AI Use Cases and Monetisation in Telecom",
            "telecom operator AI deployments, telco AI monetisation, carrier AI services, "
            "network AI use cases, AI-powered telecom products, operator digital transformation, "
            "APAC telco AI news. Focus on named operators: Singtel, Telstra, SK Telecom, KDDI, "
            "Axiata, Maxis, StarHub, Vodafone, Verizon, AT&T, Deutsche Telekom, Jio, Airtel.",
            "telecoms.com, lightreading.com, fiercetelecom.com, mobileworldlive.com, "
            "rcrwireless.com, totaltele.com, venturebeat.com, techcrunch.com",
        ),
        (
            "4. Policy, Geopolitics, and Regional Readiness",
            "AI regulation, chip export controls, government AI strategy, "
            "AI governance frameworks, geopolitics of AI, "
            "US EU China AI policy, AI safety legislation, AI trade and sanctions.",
            "axios.com, reuters.com, ft.com, politico.com, "
            "technologyreview.com, brookings.edu, bloomberg.com",
        ),
    ]

    result = {}
    for i, (title, topic, sources) in enumerate(sections):
        if i > 0:
            time.sleep(35)
        display = _SECTION_DISPLAY_NAMES.get(title, title)
        print(f"  Searching: {display}...")

        hints_block = ""
        if tldr_hints and title == "1. Enterprise AI Adoption and Ecosystem Shifts":
            hints_list = "\n".join(f"- {h}" for h in tldr_hints)
            hints_block = (
                f"\nTLDR AI highlighted these stories this week — find the original "
                f"source articles (not TLDR AI's own pages) for the most relevant ones:\n"
                f"{hints_list}\n"
            )

        prompt = (
            f"Search for the 2 most important AI news articles published between {date_range} about: {topic}\n"
            f"Prefer articles from these sources where available: {sources}. "
            "If those sources have nothing relevant this week, use any reputable tech or news publication.\n"
            f"{hints_block}\n"
            "Do not return more than one story about the same company or operator.\n\n"
            "IMPORTANT: After searching, your entire response must be ONLY a valid JSON array. "
            "No introduction, no explanation, no commentary before or after the JSON. "
            "If you find only 1 article, return just that. "
            "If you find nothing, return an empty array: []\n\n"
            "Use the exact headline from the original article as the title — do not paraphrase or rewrite it.\n"
            'Required format: [{"title":"...","url":"https://...","date":"YYYY-MM-DD",'
            '"summary":"2-3 sentences","source":"Publisher Name"}]'
        )

        resp = None
        try:
            for _retry in range(3):
                try:
                    resp = _client().messages.create(
                        model="claude-haiku-4-5",
                        max_tokens=3000,
                        tools=[{"type": "web_search_20260209", "name": "web_search", "allowed_callers": ["direct"]}],
                        messages=[{"role": "user", "content": prompt}],
                    )
                    break
                except anthropic.RateLimitError:
                    if _retry < 2:
                        print("    Rate limit — waiting 45s...", file=sys.stderr)
                        time.sleep(45)
                    else:
                        print("    Rate limit — retries exhausted.", file=sys.stderr)
        except Exception as exc:
            print(f"    Search error: {exc}", file=sys.stderr)

        if resp is None:
            result[title] = []
            print("    Found 0 articles (search failed).")
            continue

        articles = []
        for b in reversed(resp.content):
            if hasattr(b, "text") and b.text:
                try:
                    data = json.loads(_strip_json_fence(b.text))
                    if isinstance(data, list):
                        articles = data
                        break
                except (json.JSONDecodeError, ValueError):
                    pass

        result[title] = articles
        if not articles:
            print(f"    [debug] stop_reason={resp.stop_reason}", file=sys.stderr)
            for b in resp.content:
                if hasattr(b, "text") and b.text:
                    print(f"    [debug] text: {b.text[:300].replace(chr(10), ' ')!r}", file=sys.stderr)
        print(f"    Found {len(articles)} articles.")

    return result


def _make_feed_items(articles: list, end: date) -> List[FeedItem]:
    items: List[FeedItem] = []
    for art in articles:
        title = str(art.get("title", "")).strip()
        url = str(art.get("url", "")).strip()
        if not title or not url:
            continue
        try:
            pub = datetime.strptime(str(art.get("date", "")), "%Y-%m-%d").date()
        except (ValueError, TypeError):
            pub = end
        items.append(FeedItem(
            title=title,
            link=url,
            published=pub,
            summary=str(art.get("summary", "")),
            source=str(art.get("source", "")),
            score=10,
        ))
    return items


def _fetch_competitor_moves(start: date, end: date) -> list:
    date_range = f"{start.strftime('%B %d')} to {end.strftime('%B %d, %Y')}"
    prompt = (
        f"Search for stories from {date_range} where a named TELECOM OPERATOR took a "
        f"specific AI action. Only include stories where one of these carriers is the "
        f"main subject: Singtel, Telstra, Globe Telecom, KDDI, SK Telecom, SoftBank, "
        f"Axiata, Maxis, AIS, Indosat, StarHub, PLDT, NTT, Jio, Airtel, Vodafone, "
        f"Deutsche Telekom, Verizon, AT&T, T-Mobile.\n\n"
        "A qualifying story must show the carrier doing one of these things:\n"
        "- Launching or deploying an AI product or service to customers\n"
        "- Signing a partnership to deliver AI to enterprise or consumer customers\n"
        "- Running a network AI trial with measurable results\n"
        "- Making a significant AI investment, acquisition, or joint venture\n\n"
        "Do NOT include: chipmaker announcements, equipment vendor conference keynotes, "
        "general data centre builds by non-operators, or AI news not tied to a named carrier.\n\n"
        "Return at most one story per carrier — do not include two stories about the same operator.\n\n"
        "Find up to 3 qualifying stories. "
        "Output ONLY a JSON array, no prose:\n"
        '[{"company":"SK Telecom","move":"one sentence: what the carrier did and with whom",'
        '"implication":"one sentence: why this matters for other telcos",'
        '"date":"YYYY-MM-DD","url":"https://..."}]'
    )

    resp = None
    try:
        for _retry in range(3):
            try:
                resp = _client().messages.create(
                    model="claude-haiku-4-5",
                    max_tokens=2000,
                    tools=[{"type": "web_search_20260209", "name": "web_search", "allowed_callers": ["direct"]}],
                    messages=[{"role": "user", "content": prompt}],
                )
                break
            except anthropic.RateLimitError:
                if _retry < 2:
                    print("    Rate limit — waiting 45s...", file=sys.stderr)
                    time.sleep(45)
                else:
                    print("    Rate limit — retries exhausted.", file=sys.stderr)
    except Exception as exc:
        print(f"  Competitor radar search error: {exc}", file=sys.stderr)
        return []

    if resp is None:
        return []

    for b in reversed(resp.content):
        if hasattr(b, "text") and b.text:
            try:
                data = json.loads(_strip_json_fence(b.text))
                if isinstance(data, list):
                    return data
            except (json.JSONDecodeError, ValueError):
                pass
    return []


def _move_to_feeditem(move: dict, end: date) -> FeedItem:
    try:
        pub = datetime.strptime(str(move.get("date", "")), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        pub = end
    return FeedItem(
        title=str(move.get("move", "")).replace(" — ", ", ").replace("—", "-"),
        link=str(move.get("url", "")),
        published=pub,
        summary=str(move.get("implication", "")).replace(" — ", ", ").replace("—", "-"),
        source=str(move.get("company", "")),
        score=20,
    )


# ---------------------------------------------------------------------------
# AI API call 1: section insights (card titles + signals)
# ---------------------------------------------------------------------------

def generate_section_insights(section_items: dict, tldr_items: list, competitor_moves: list = None) -> dict:
    blocks = []
    for config in SECTION_CONFIGS:
        items = list(section_items.get(config.title, []))[:6]
        if is_telecom_section(config.title) and competitor_moves:
            headlines = [
                f"- {m.get('company', '')}: {m.get('move', '')}"
                for m in competitor_moves[:6]
            ] or ["- (no articles this week)"]
        else:
            headlines = [f"- {item.title}" for item in items] or ["- (no articles this week)"]
        blocks.append(f"**{config.title}**\n" + "\n".join(headlines))

    prompt = (
        "You are writing an internal AI weekly digest for Singtel's senior leadership team.\n\n"
        "For each of the 4 sections below, write:\n\n"
        "  card_title — 5 to 8 words. Write like a newspaper front page headline: "
        "bold, opinionated, specific to THIS WEEK. Take a stance or create tension, "
        "do not just describe what happened. Do not use em dashes. "
        "Sentence case only: capitalise the first word and proper nouns, all other words lowercase. "
        "GROUNDING RULE: card_title must only name companies, products, technologies, or events "
        "that appear in the headlines provided. Never invent or assume facts not present. "
        "If the headlines are limited, write a title that reflects what IS there, not what might be inferred. "
        "Do not use the words 'workflow', 'workflows', or 'agentic' unless those exact words appear "
        "in 3 or more of the provided headlines for that section. "
        "For the Policy section specifically: name a concrete mechanism, country, or regulation "
        "(e.g. chip export controls, EU AI Act, US executive order, China GPU ban) — "
        "never use vague geopolitical framing like 'blocs', 'fracturing', or 'world order'. "
        "Bad: 'Microsoft releases new AI model this week', 'The AI world is splitting into blocs', "
        "'Enterprise AI moves into workflows'. "
        "Good: 'OpenAI is quietly losing the enterprise', "
        "'Asia just moved ahead on AI infrastructure', "
        "'US chip controls are reshaping who builds AI'.\n\n"
        "  signal — exactly 2 sentences, 40 words max. One sentence on what happened "
        "(name the specific companies or technologies from the headlines). "
        "One sentence on what it means now. "
        "Do not pad. Do not use em dashes. No generic statements. "
        "Only reference companies or events that appear in the headlines provided.\n\n"
        "Do not repeat the same company, product, or story across different sections. "
        "Each section must cover distinct ground.\n\n"
        "This week's top headlines:\n\n"
        + "\n\n".join(blocks)
        + "\n\nReturn ONLY valid JSON — no commentary, no markdown fences:\n"
        "{\n"
        f'  "{_ENT}": {{"card_title": "...", "signal": "..."}},\n'
        f'  "{_INFRA}": {{"card_title": "...", "signal": "..."}},\n'
        f'  "{_TELCO}": {{"card_title": "...", "signal": "..."}},\n'
        f'  "{_POL}": {{"card_title": "...", "signal": "..."}}\n'
        "}"
    )

    resp = _client().messages.create(
        model="claude-sonnet-4-6",
        max_tokens=1800,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = _strip_json_fence(resp.content[0].text)
    return json.loads(raw)


# ---------------------------------------------------------------------------
# AI API call 2: all article summaries
# ---------------------------------------------------------------------------

def generate_all_summaries(section_items: dict, competitor_moves: list) -> dict:
    entries = []

    for config in SECTION_CONFIGS:
        for item in section_items.get(config.title, []):
            snippet = ""
            if item.summary and not is_summary_just_title(item):
                snippet = item.summary[:800]
            entries.append({
                "idx": str(len(entries)),
                "link": item.link,
                "type": "article",
                "title": item.title,
                "snippet": snippet,
                "section": config.title,
            })

    for m in competitor_moves[:3]:
        company = str(m.get("company", ""))
        entries.append({
            "idx": str(len(entries)),
            "link": str(m.get("url", "")),
            "type": "telecom",
            "title": f"{company}: {m.get('move', '')}",
            "snippet": str(m.get("implication", "")),
            "section": "3. AI Use Cases and Monetisation in Telecom",
            "company": company,
        })

    if not entries:
        return {}

    items_text = "\n\n".join(
        (
            f'[{e["idx"]}] {e["title"]}\n'
            f'Section: {e["section"]}\n'
            f'Excerpt: {e["snippet"] or "(no excerpt)"}'
        ) if e["type"] == "article" else (
            f'[{e["idx"]}] {e["company"]} (telecom operator move)\n'
            f'What they did: {e["title"]}\n'
            f'Context: {e["snippet"] or "(no context)"}'
        )
        for e in entries
    )

    prompt = (
        "Write concise article briefings for Singtel's senior leadership.\n\n"
        "Use this EXACT HTML format for each (~150 words total):\n\n"
        "<p>[2-3 sentences: what happened, who, key numbers]</p>\n"
        "<ul>\n"
        "<li>[Specific fact or metric]</li>\n"
        "<li>[Specific fact or metric]</li>\n"
        "<li>[Specific fact or metric]</li>\n"
        "</ul>\n"
        "<p><strong>Telco impact:</strong> [1-2 sentences — what this means "
        "specifically for telecom operators or carriers]</p>\n\n"
        "Rules: factual and specific, no hype, no filler, no em dashes (do not use the character —). "
        "Telco impact must be carrier-relevant, not generic AI commentary.\n\n"
        f"{items_text}\n\n"
        "Return ONLY valid JSON — no commentary, no markdown:\n"
        '{"0": "<p>...</p><ul>...</ul><p><strong>Telco impact:</strong>...</p>", "1": "...", ...}\n'
        "Use the exact numeric index from the brackets as the key."
    )

    resp = _client().messages.create(
        model="claude-sonnet-4-6",
        max_tokens=6000,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = _strip_json_fence(resp.content[0].text)
    index_map = json.loads(raw)
    result = {}
    for k, html_summary in index_map.items():
        idx = int(k)
        if idx < len(entries) and entries[idx]["link"]:
            result[entries[idx]["link"]] = html_summary
    return result


# ---------------------------------------------------------------------------
# Rule-based glance summary fallbacks
# ---------------------------------------------------------------------------

def glance_text(items: Sequence[FeedItem]) -> str:
    return " ".join(f"{item.title} {item.summary}" for item in items).lower()


def has_signal(text: str, terms: Sequence[str]) -> bool:
    return any(term in text for term in terms)


def sentence_from_parts(parts: Sequence[str], fallback: str) -> str:
    unique = []
    for p in parts:
        if p and p not in unique:
            unique.append(p)
    if not unique:
        return fallback
    sentence = ", while ".join(unique[:2])
    return sentence[0].upper() + sentence[1:].rstrip(".") + "."


def enterprise_agent_glance_summary(tldr_items: Sequence[FeedItem], enterprise_items: Sequence[FeedItem]) -> str:
    text = glance_text(list(tldr_items) + list(enterprise_items))
    parts = []
    if has_signal(text, ("agent", "memory", "vibe", "workflow")):
        parts.append("agent memory and workflow tools are moving AI closer to repeatable enterprise processes")
    if has_signal(text, ("cursor", "coding", "developer", "code", "vulnerab", "patch")):
        parts.append("coding and security use cases remain lead paths for enterprise AI adoption")
    if has_signal(text, ("openai", "anthropic", "mistral", "claude", "grok", "model")):
        parts.append("model access and platform distribution are still shifting quickly")
    return sentence_from_parts(
        parts,
        "Enterprise AI is shifting from standalone model access toward agents, developer tools, and embedded workflows.",
    )


def infrastructure_glance_summary(items: Sequence[FeedItem]) -> str:
    text = glance_text(items)
    parts = []
    if has_signal(text, ("memory", "capex", "component", "chip cost", "budget")):
        parts.append("memory and chip costs are pushing AI infrastructure spending higher")
    if has_signal(text, ("data center", "datacenter", "data centre", "cloud", "server")):
        parts.append("cloud and data-centre providers are adding capacity and new compute options")
    if has_signal(text, ("energy", "power", "electricity", "grid", "cooling")):
        parts.append("power availability is becoming a constraint on AI infrastructure growth")
    if has_signal(text, ("gpu", "tpu", "arm", "qualcomm", "nvidia", "accelerator")):
        parts.append("accelerator competition is broadening beyond a single chip supplier")
    return sentence_from_parts(
        parts,
        "Infrastructure stories point to continued pressure on AI compute, cloud capacity, power, and capital allocation.",
    )


def telecom_glance_summary(items: Sequence[FeedItem]) -> str:
    text = glance_text(items)
    parts = []
    if has_signal(text, ("network automation", "network", "operations", "service assurance")):
        parts.append("network automation is a near-term telco AI efficiency and service-quality play")
    if has_signal(text, ("customer", "contact", "cx", "copilot", "care")):
        parts.append("customer-facing AI remains a visible path for service differentiation")
    if has_signal(text, ("gpu cloud", "edge", "ai as a service", "ai-as-a-service", "b2b")):
        parts.append("telcos are exploring AI infrastructure and B2B AI services as new revenue pools")
    if has_signal(text, ("orange", "telefonica", "vodafone", "sk telecom", "deutsche telekom", "singtel")):
        parts.append("operator launches are useful benchmarks for AI monetisation strategy")
    return sentence_from_parts(
        parts,
        "Telecom AI stories show operators moving from experimentation toward monetisable services and operating improvements.",
    )


def policy_geopolitics_glance_summary(items: Sequence[FeedItem]) -> str:
    text = glance_text(items)
    parts = []
    if has_signal(text, ("china", "export", "restriction", "control", "sanction")):
        parts.append("US-China chip controls continue to shape access to AI compute")
    if has_signal(text, ("singapore", "apac", "governance", "regulation", "sovereign")):
        parts.append("AI governance and sovereignty are becoming regional readiness questions")
    if has_signal(text, ("siri", "apple intelligence", "lawsuit", "settlement", "false advertising")):
        parts.append("customer-facing AI claims are becoming legal and trust-risk signals")
    if has_signal(text, ("workforce", "jobs council", "upskilling", "workers", "transition")):
        parts.append("workforce readiness is moving into the policy response")
    return sentence_from_parts(
        parts,
        "Policy and geopolitical stories keep AI compute access, governance, and regional readiness in focus.",
    )


# ---------------------------------------------------------------------------
# Headline generation (V5 logic, used for Full Stories bold titles)
# ---------------------------------------------------------------------------

SUMMARY_STOPWORDS = {
    "about", "after", "again", "against", "their", "there", "these",
    "those", "through", "under", "where", "which", "while", "would",
}


def meaningful_title_keywords(title: str) -> List[str]:
    words = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9'-]{3,}", title.lower())
    keywords = []
    for word in words:
        if word in SUMMARY_STOPWORDS or word in keywords:
            continue
        keywords.append(word)
    return keywords[:12]


def story_insight_headline(item: FeedItem, section_title: str, context: str = "") -> str:
    text = f"{item.title} {item.summary} {context}".lower()

    if is_enterprise_section(section_title):
        if "openai" in text and ("aws" in text or "bedrock" in text):
            return "OpenAI's AWS move makes enterprise model access more multi-cloud"
        if "claude security" in text or ("anthropic" in text and ("security" in text or "vulnerab" in text)):
            return "Claude is moving from chatbot to enterprise security workflow"
        if "coding agent" in text and ("credential" in text or "breach" in text or "attack" in text):
            return "AI coding agents are creating a new identity-security control point"
        if "agent" in text or "workflow" in text:
            return "Agent tooling is shifting AI adoption from experiments into workflows"
        if "developer" in text or "coding" in text:
            return "Developer platforms remain the fastest route for enterprise AI distribution"
        if "cloud" in text or "model" in text:
            return "Model access is becoming a cloud-platform distribution contest"
        return "Enterprise AI is moving closer to daily operating workflows"

    if is_infrastructure_section(section_title):
        if ("energy" in text or "power" in text) and ("data centre" in text or "data center" in text):
            return "AI infrastructure is becoming an energy-resilience problem"
        if "cost" in text or "capex" in text or "rising" in text:
            return "AI data-centre demand is pushing infrastructure costs higher"
        if "data centre" in text or "data center" in text or "datacenter" in text:
            return "Data-centre capacity remains a bottleneck for AI scaling"
        if "gpu" in text or "chip" in text or "memory" in text or "tpu" in text:
            return "Compute supply is still the constraint behind AI growth"
        if "edge" in text or "gpu cloud" in text:
            return "Distributed compute is becoming part of the AI infrastructure race"
        return "AI infrastructure economics are shaping where firms can compete"

    if is_telecom_section(section_title):
        if "sk telecom" in text or ("sk group" in text and "ai ecosystem" in text):
            return "SK Telecom is using AI infrastructure partnerships to expand regional ecosystem plays"
        if "gpu cloud" in text or "ai-as-a-service" in text or "ai as a service" in text:
            return "Telcos are testing GPU cloud as an AI-as-a-service revenue lane"
        if "network automation" in text or ("network" in text and "automation" in text):
            return "Network automation remains the clearest telco AI efficiency play"
        if "customer" in text or "contact" in text:
            return "Customer-facing AI is becoming a telco service-differentiation layer"
        return "Telcos are looking for AI use cases that convert into revenue or efficiency"

    if is_policy_section(section_title):
        if any(term in text for term in ("siri", "apple intelligence", "false advertising", "consumer protection")):
            return "Apple's Siri settlement makes AI feature promises a legal-risk issue"
        if "export control" in text or ("china" in text and ("chip" in text or "us" in text)):
            return "Export controls remain central but insufficient in US-China AI competition"
        if "governance" in text or "regulation" in text or "framework" in text:
            return "Agentic AI is pushing governance gaps into board-level risk"
        if "singapore" in text or "apac" in text or "asia" in text:
            return "Regional AI readiness is becoming a policy and workforce question"
        if "sovereign" in text or "national security" in text:
            return "AI capability is now tied to national technology sovereignty"
        return "Policy choices are becoming practical constraints on AI deployment"

    return "AI market movement worth watching this week"


def source_title_headline(item: FeedItem, max_chars: int = 105) -> str:
    title = fix_mojibake(item.title).strip().rstrip(".")
    if len(title) <= max_chars:
        return title
    return title[: max_chars - 1].rsplit(" ", 1)[0].rstrip(".,;:") + "."


def story_headline_candidates(item: FeedItem) -> List[str]:
    candidate = ensure_sentence(source_title_headline(item)).rstrip(".")
    return [candidate] if candidate else []


def unique_story_headline(
    item: FeedItem,
    used_headlines: set,
) -> str:
    for candidate in story_headline_candidates(item):
        key = normalize_title(candidate)
        if key not in used_headlines:
            used_headlines.add(key)
            return candidate
    fallback = source_title_headline(item, max_chars=88)
    pub = publisher_name(item, item.link)
    candidate = f"{fallback} ({pub})"
    used_headlines.add(normalize_title(candidate))
    return candidate


# ---------------------------------------------------------------------------
# Core V6-style rendering functions
# ---------------------------------------------------------------------------

def scan_source_page(item: FeedItem) -> SourceScan:
    """Skip HTTP scraping — AI summaries replace scraped text."""
    return SourceScan(text="", url=item.link, status="skipped")


def section_why_it_matters(title: str) -> str:
    """Returns empty — Singtel lens stripped from output."""
    return ""


def section_signal(title: str, items: Sequence[FeedItem], tldr_items: Sequence[FeedItem] = ()) -> str:
    key = _section_key(title)
    if key:
        sig = _section_insights.get(key, {}).get("signal")
        if sig:
            return sig
    # Rule-based fallback
    visible = list(dedupe_items(items))
    visible.sort(key=lambda i: i.published or date.min, reverse=True)
    visible = visible[:EMAIL_MAX_SECTION_ITEMS]
    if is_enterprise_section(title):
        return enterprise_agent_glance_summary(
            sorted(tldr_items, key=lambda i: i.published, reverse=True)[:EMAIL_MAX_TLDR_ITEMS],
            visible,
        )
    if is_infrastructure_section(title):
        return infrastructure_glance_summary(visible)
    if is_telecom_section(title):
        return telecom_glance_summary(visible)
    if is_policy_section(title):
        return policy_geopolitics_glance_summary(visible)
    return "Selected stories indicate where the AI market moved during this coverage window."


def detailed_article_summary(item: FeedItem, section_title: str, context: str = "") -> str:
    if item.link in _article_summaries:
        return _article_summaries[item.link]
    if item.summary and not is_summary_just_title(item):
        return item.summary
    return "Full article available at the link below."


def visible_email_items(items: Sequence[FeedItem]) -> List[FeedItem]:
    """Newest-first sort."""
    deduped = list(dedupe_items(items))
    deduped.sort(key=lambda i: i.published or date.min, reverse=True)
    return deduped[:EMAIL_MAX_SECTION_ITEMS]


def visible_detail_items(
    items: Sequence[FeedItem],
    config: Optional[SectionConfig] = None,
    coverage_start: Optional[date] = None,
    coverage_end: Optional[date] = None,
) -> List[FeedItem]:
    """Skip URL scraping — AI summaries replace scraped content."""
    candidates = list(dedupe_items(items))
    if config and is_telecom_section(config.title):
        candidates.sort(key=lambda i: (-(i.score or 0), -(i.published.toordinal() if i.published else 0)))
    else:
        candidates.sort(key=lambda i: i.published or date.min, reverse=True)
    return candidates[:EMAIL_MAX_SECTION_ITEMS]


def section_display_title(title: str) -> str:
    if title in _SECTION_DISPLAY_NAMES:
        return _SECTION_DISPLAY_NAMES[title]
    for prefix in ("Act on: ", "Track: ", "Benchmark: ", "Assess: "):
        if title.startswith(prefix):
            return title[len(prefix):]
    return title


def weekly_glance_cards(
    tldr_items: Sequence[FeedItem],
    section_items: Dict[str, Sequence[FeedItem]],
    coverage_start: Optional[date] = None,
    coverage_end: Optional[date] = None,
) -> Tuple:
    ent_key = "1. Enterprise AI Adoption and Ecosystem Shifts"
    infra_key = "2. AI Infrastructure, Cost, and Investment Trends"
    telco_key = "3. AI Use Cases and Monetisation in Telecom"
    pol_key = "4. Policy, Geopolitics, and Regional Readiness"

    ent_items = visible_detail_items(section_items.get(ent_key, []))
    infra_items = visible_detail_items(section_items.get(infra_key, []))
    telco_items = visible_detail_items(section_items.get(telco_key, []))
    pol_items = visible_detail_items(section_items.get(pol_key, []))
    tldr_visible = sorted(tldr_items, key=lambda i: i.published, reverse=True)[:EMAIL_MAX_TLDR_ITEMS]

    ent_ins = _section_insights.get(_ENT, {})
    infra_ins = _section_insights.get(_INFRA, {})
    telco_ins = _section_insights.get(_TELCO, {})
    pol_ins = _section_insights.get(_POL, {})

    ent_title = ent_ins.get("card_title") or "Enterprise AI moves into workflows"
    ent_signal = ent_ins.get("signal") or enterprise_agent_glance_summary(tldr_visible, ent_items)

    infra_title = infra_ins.get("card_title") or "Compute economics shape AI strategy"
    infra_signal = infra_ins.get("signal") or infrastructure_glance_summary(infra_items)

    pol_title = pol_ins.get("card_title") or "Policy and sovereignty stay material"
    pol_signal = pol_ins.get("signal") or policy_geopolitics_glance_summary(pol_items)

    ai_telco_title = telco_ins.get("card_title", "")
    ai_telco_signal = telco_ins.get("signal", "")
    if _competitor_moves:
        top = _competitor_moves[0]
        implication = ai_telco_signal or str(top.get("implication", "")).replace(" — ", ", ").replace("—", "-")
    else:
        implication = ai_telco_signal or telecom_glance_summary(telco_items)
    telco_title = ai_telco_title or (
        f"{_competitor_moves[0].get('company', 'Telcos')} leads this week"
        if _competitor_moves else "Telcos look for monetisable AI plays"
    )

    # Order matches _RENDER_CONFIGS: Telecom, Enterprise, Infrastructure, Policy
    return (
        (telco_title, implication, "#telecom-ai-monetisation", "Read more"),
        (ent_title, ent_signal, "#enterprise-ai-adoption", "Read more"),
        (infra_title, infra_signal, "#ai-infrastructure-investment", "Read more"),
        (pol_title, pol_signal, "#policy-geopolitics-regional-readiness", "Read more"),
    )


# ---------------------------------------------------------------------------
# Email rendering
# ---------------------------------------------------------------------------

def email_section(title: str, anchor: str, body: str) -> str:
    return f"""
          <tr>
            <td style="padding: 0 34px 24px 34px;">
              <a id="{escape_attr(anchor)}" name="{escape_attr(anchor)}" style="font-size: 0; line-height: 0; color: #ffffff; text-decoration: none;">&nbsp;</a>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-bottom: 1px solid #e5eaf0;">
                <tr>
                  <td style="padding: 0 0 14px 0;">
                    <h2 style="margin: 0; color: #162334; font-family: Arial, Helvetica, sans-serif; font-size: 21px; line-height: 27px; font-weight: 700;">{escape(title)}</h2>
                  </td>
                </tr>
{body}
              </table>
            </td>
          </tr>"""


def render_news_brief(item: FeedItem, section_title: str, used_headlines: Optional[set] = None) -> str:
    scan = scan_source_page(item)
    context = scan.text
    if used_headlines is None:
        used_headlines = set()
    insight = unique_story_headline(item, used_headlines)
    summary = ensure_sentence(detailed_article_summary(item, section_title, context))
    article_link = scan.url if not is_google_news_url(scan.url) else item.link
    pub = publisher_name(item, article_link)
    detail_anchor = article_detail_id(section_title, item)
    return f"""
                <tr>
                  <td style="padding: 13px 0; border-top: 1px solid #edf1f5;">
                    <a id="{escape_attr(detail_anchor)}" name="{escape_attr(detail_anchor)}" style="font-size: 0; line-height: 0; color: #ffffff; text-decoration: none;">&nbsp;</a>
                    <div style="margin: 0 0 6px 0; color: #162334; font-family: Arial, Helvetica, sans-serif; font-size: 16px; line-height: 22px; font-weight: 700;">{escape(insight)}</div>
                    <div style="margin: 0 0 8px 0; color: #3c4858; font-family: Arial, Helvetica, sans-serif; font-size: 14px; line-height: 21px;">{escape(summary)}</div>
                    <div style="margin: 0; color: #657386; font-family: Arial, Helvetica, sans-serif; font-size: 12px; line-height: 17px;">
                      {escape(format_date(item.published))} | {escape(pub)} | <a href="{escape_attr(article_link)}" style="color: #064f9e; text-decoration: underline;">{escape(fix_mojibake(item.title))}</a>
                    </div>
                  </td>
                </tr>"""


def render_article_briefs_section(
    tldr_items: Sequence[FeedItem],
    section_items: Dict[str, Sequence[FeedItem]],
    coverage_start: Optional[date] = None,
    coverage_end: Optional[date] = None,
) -> str:
    rows = []
    for config in _RENDER_CONFIGS:
        visible_items = visible_detail_items(
            section_items.get(config.title, []),
            config,
            coverage_start,
            coverage_end,
        )
        if not visible_items:
            continue
        anchor = section_id(config.title)
        display_title = section_display_title(config.title)
        rows.append(
            f"""
                <tr>
                  <td style="padding: 18px 0 6px 0; border-top: 2px solid #dfe6ef;">
                    <a id="{escape_attr(anchor)}" name="{escape_attr(anchor)}" style="font-size: 0; line-height: 0; color: #ffffff; text-decoration: none;">&nbsp;</a>
                    <h3 style="margin: 0; color: #162334; font-family: Arial, Helvetica, sans-serif; font-size: 15px; line-height: 21px; font-weight: 700;">{escape(display_title)}</h3>
                  </td>
                </tr>"""
        )
        used_headlines: set = set()
        for item in visible_items:
            rows.append(render_news_brief(item, config.title, used_headlines))
    return email_section("Full Stories", "article-briefs", "".join(rows))


def render_email_at_a_glance(
    tldr_items: Sequence[FeedItem],
    section_items: Dict[str, Sequence[FeedItem]],
    coverage_start: Optional[date] = None,
    coverage_end: Optional[date] = None,
) -> str:
    cards = weekly_glance_cards(tldr_items, section_items, coverage_start, coverage_end)
    # _RENDER_CONFIGS aligns with card order: Telecom, Enterprise, Infrastructure, Policy
    section_titles = [config.title for config in _RENDER_CONFIGS]

    rows = []
    for index in range(0, len(cards), 2):
        cells = []
        for card_offset, (title, summary, href, link_text) in enumerate(cards[index: index + 2]):
            section_title = section_titles[index + card_offset] if (index + card_offset) < len(section_titles) else ""
            why = ensure_sentence(section_why_it_matters(section_title))
            cells.append(
                f"""
                    <td width="50%" valign="top" style="padding: 0 6px 18px 0;">
                      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background: #f7f9fc; border: 1px solid #dfe6ef;">
                        <tr>
                          <td valign="top" style="border-left: 4px solid #2e6f95; padding: 14px 14px 12px 14px;">
                            <div style="margin: 0 0 8px 0; color: #162334; font-family: Arial, Helvetica, sans-serif; font-size: 15px; line-height: 20px; font-weight: 700;">{escape(title)}</div>
                            <div style="margin: 0 0 6px 0; color: #3c4858; font-family: Arial, Helvetica, sans-serif; font-size: 13px; line-height: 19px;"><span style="color: #162334; font-weight: 700;">This week:</span> {escape(summary)}</div>
                            <div style="margin: 0 0 10px 0; color: #3c4858; font-family: Arial, Helvetica, sans-serif; font-size: 13px; line-height: 19px;"><span style="color: #162334; font-weight: 700;">Singtel lens:</span> {escape(why)}</div>
                            <div style="font-family: Arial, Helvetica, sans-serif; font-size: 11px; line-height: 15px; font-weight: 700; letter-spacing: .3px; text-transform: uppercase;"><a href="{escape_attr(href)}" style="color: #064f9e; text-decoration: underline;">{escape(link_text)}</a></div>
                          </td>
                        </tr>
                      </table>
                    </td>"""
            )
        if len(cells) == 1:
            cells.append('<td width="50%" style="padding: 0 0 18px 6px;">&nbsp;</td>')
        rows.append(
            f"""
                <tr>
{''.join(cells)}
                </tr>"""
        )

    body = f"""
                <tr>
                  <td style="padding: 6px 0 8px 0;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
{''.join(rows)}
                    </table>
                  </td>
                </tr>"""
    return email_section("At a Glance", "at-a-glance", body)


def render_email_html(
    start: date,
    end: date,
    tldr_items: Sequence[FeedItem],
    section_items: Dict[str, Sequence[FeedItem]],
) -> str:
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    sections_html = "\n".join([
        render_email_at_a_glance(tldr_items, section_items, start, end),
        render_article_briefs_section(tldr_items, section_items, start, end),
    ])
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AI Weekly Digest - {escape(format_date(end))}</title>
</head>
<body style="margin: 0; padding: 0; background: #f2f4f7; color: #17202a;">
  <!-- generated {escape(generated_at)} -->
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background: #f2f4f7; margin: 0; padding: 0;">
    <tr>
      <td align="center" style="padding: 24px 12px;">
        <table role="presentation" width="680" cellpadding="0" cellspacing="0" border="0" style="width: 680px; max-width: 680px; background: #ffffff; border: 1px solid #d8dee7;">
          <tr>
            <td style="padding: 28px 34px 24px 34px; background: #162334;">
              <div style="margin: 0 0 9px 0; color: #9ed0ef; font-family: Arial, Helvetica, sans-serif; font-size: 12px; line-height: 16px; font-weight: 700; letter-spacing: 1px; text-transform: uppercase;">{escape(format_date(start))} - {escape(format_date(end))}</div>
              <div style="margin: 0; color: #ffffff; font-family: Arial, Helvetica, sans-serif; font-size: 29px; line-height: 34px; font-weight: 700;">AI Weekly Digest</div>
            </td>
          </tr>
          <tr>
            <td style="height: 30px; line-height: 30px; font-size: 1px;">&nbsp;</td>
          </tr>
{sections_html}
          <tr>
            <td style="padding: 18px 34px 25px 34px; background: #f8fafc; color: #657386; font-family: Arial, Helvetica, sans-serif; font-size: 13px; line-height: 19px;">
              Internal draft for review.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTML post-processing
# ---------------------------------------------------------------------------

def _post_process_html(html: str) -> str:
    # Remove Singtel lens rows
    html = "\n".join(line for line in html.split("\n") if "Singtel lens:" not in line)

    # Remove "This week:" label
    html = html.replace('<span style="color: #162334; font-weight: 700;">This week:</span> ', "")

    # Replace em dashes
    html = html.replace(" — ", ", ").replace("—", "-")

    # Remove "Full Stories" H2 heading
    html = re.sub(
        r'<tr>\s*<td[^>]*>\s*<h2[^>]*>\s*Full Stories\s*</h2>\s*</td>\s*</tr>',
        "",
        html,
        flags=re.DOTALL,
    )

    # Unescape AI-generated HTML in summary divs
    _SUMMARY_DIV_RE = re.compile(
        r'(<div style="margin: 0 0 8px 0; color: #3c4858;'
        r' font-family: Arial, Helvetica, sans-serif;'
        r' font-size: 14px; line-height: 21px;">)'
        r"(.*?)"
        r"(</div>)",
        re.DOTALL,
    )

    def _style_summary(m):
        content = _html_lib.unescape(m.group(2))
        content = content.replace("<ul>", '<ul style="margin: 10px 0 14px 0; padding-left: 20px;">')
        content = content.replace("<li>", '<li style="margin-bottom: 6px;">')
        content = content.replace(
            "<p><strong>Telco impact:</strong>",
            '<p style="margin-top: 14px;"><strong>Telco impact:</strong>',
        )
        return m.group(1) + content + m.group(3)

    html = _SUMMARY_DIV_RE.sub(_style_summary, html)

    # Equal-height At a Glance cards
    equal_height_css = (
        "<style>\n"
        "@media screen {\n"
        '  td[style*="padding: 0 6px 18px 0"],\n'
        '  td[style*="padding: 0 0 18px 6px"] {\n'
        "    height: 1px;\n"
        "  }\n"
        '  td[style*="padding: 0 6px 18px 0"] > table,\n'
        '  td[style*="padding: 0 0 18px 6px"] > table {\n'
        "    height: 100%;\n"
        "  }\n"
        '  td[style*="border-left: 4px solid #2e6f95"] {\n'
        "    height: 100%;\n"
        "    vertical-align: top;\n"
        "    display: flex !important;\n"
        "    flex-direction: column;\n"
        "    box-sizing: border-box;\n"
        "  }\n"
        '  td[style*="border-left: 4px solid #2e6f95"] > div:last-child {\n'
        "    margin-top: auto;\n"
        "    padding-top: 12px;\n"
        "  }\n"
        "}\n"
        "</style>\n"
    )
    html = html.replace("</head>", equal_height_css + "</head>", 1)

    return html


# ---------------------------------------------------------------------------
# Main generate function
# ---------------------------------------------------------------------------

def generate(
    start: date,
    end: date,
    output: Path,
    write_archive_copy: bool = True,
    publish_to_sharepoint_sync: bool = True,
    generated_on: Optional[date] = None,
) -> None:
    # Reset per-run caches
    _section_insights.clear()
    _article_summaries.clear()
    _competitor_moves.clear()

    # 1. Fetch TLDR AI headlines as search hints
    tldr_items: List[FeedItem] = []
    tldr_hints: List[str] = []
    try:
        tldr_items = fetch_tldr_items(start, end)
        tldr_hints = [item.title for item in tldr_items if item.title][:9]
        print(f"  TLDR AI RSS: {len(tldr_hints)} headlines fetched as search hints.")
    except Exception as exc:
        print(f"  TLDR AI RSS unavailable ({exc}), continuing without hints.", file=sys.stderr)

    # 2. Fetch articles via web search
    section_items: Dict[str, List[FeedItem]] = {config.title: [] for config in SECTION_CONFIGS}
    print("Fetching articles via web search (4 sections)...")
    try:
        raw_all = _fetch_all_sections_via_web_search(start, end, tldr_hints=tldr_hints)
        for title, articles in raw_all.items():
            if title in section_items:
                section_items[title] = _make_feed_items(articles, end)
    except Exception as exc:
        print(f"  Warning: web search failed ({exc}).", file=sys.stderr)

    # 3. Strip articles outside coverage window (allow 1 day before start for timezone edge cases)
    _no_date_filter = {"2. AI Infrastructure, Cost, and Investment Trends"}
    filter_start = start - timedelta(days=1)
    for config in SECTION_CONFIGS:
        if config.title in _no_date_filter:
            display = _SECTION_DISPLAY_NAMES.get(config.title, config.title)
            print(f"  {display}: {len(section_items[config.title])} articles (date filter skipped)")
            continue
        before = len(section_items[config.title])
        section_items[config.title] = [
            i for i in section_items[config.title]
            if not i.published or (filter_start <= i.published <= end)
        ]
        after = len(section_items[config.title])
        display = _SECTION_DISPLAY_NAMES.get(config.title, config.title)
        print(f"  {display}: {after} articles" + (f" ({before - after} filtered by date)" if before != after else ""))

    # 4. Cross-section dedup — by URL and by story signature (catches same story from different sources)
    seen_urls: set = set()
    seen_stories: set = set()
    for config in SECTION_CONFIGS:
        unique = []
        for i in section_items[config.title]:
            sig = story_signature(i)
            if i.link not in seen_urls and sig not in seen_stories:
                unique.append(i)
                seen_urls.add(i.link)
                seen_stories.add(sig)
        section_items[config.title] = unique

    # 5. Competitor Radar
    print("  Searching: Telecom & Industry Watch (carrier moves)...")
    time.sleep(35)
    try:
        moves = _fetch_competitor_moves(start, end)
        _competitor_moves.extend(moves)
        print(f"    Found {len(moves)} competitor moves.")
    except Exception as exc:
        print(f"  Competitor radar failed ({exc}).", file=sys.stderr)

    # Fallback: use Section 3 articles if no carrier moves found
    if not _competitor_moves:
        telco_key = "3. AI Use Cases and Monetisation in Telecom"
        for item in section_items.get(telco_key, [])[:3]:
            _competitor_moves.append({
                "company": item.source or "Industry",
                "move": item.title,
                "implication": item.summary[:200] if item.summary else "",
                "date": item.published.isoformat() if item.published else "",
                "url": item.link,
            })
        if _competitor_moves:
            print(f"    Using {len(_competitor_moves)} section 3 articles as fallback.")

    # 6. Generate section insights (card titles + signals)
    print("Calling Claude API: generating section insights...")
    try:
        insights = generate_section_insights(section_items, tldr_items, competitor_moves=_competitor_moves)
        _section_insights.update(insights)
        print(f"  Got insights for {len(insights)} sections.")
    except Exception as exc:
        print(f"Warning: section insights failed ({exc}). Using rule-based fallbacks.", file=sys.stderr)

    # 7. Generate all article summaries
    print("Calling Claude API: generating all summaries...")
    try:
        summaries = generate_all_summaries(section_items, _competitor_moves)
        _article_summaries.update(summaries)
        total = sum(len(v) for v in section_items.values()) + len(_competitor_moves)
        print(f"  Got summaries for {len(summaries)}/{total} items.")
    except Exception as exc:
        print(f"Warning: summaries failed ({exc}). Using RSS snippets.", file=sys.stderr)

    # 8. Merge competitor moves into Section 3 as FeedItems
    telco_key = "3. AI Use Cases and Monetisation in Telecom"
    existing_urls = {item.link for item in section_items.get(telco_key, [])}
    telco_articles = section_items.get(telco_key, [])
    for move in _competitor_moves:
        url = str(move.get("url", ""))
        company_key = str(move.get("company", "")).lower()
        if url and url in existing_urls:
            continue
        already_covered = any(company_key in item.title.lower() for item in telco_articles)
        if already_covered:
            continue
        section_items[telco_key].insert(0, _move_to_feeditem(move, end))
        existing_urls.add(url)

    # 9. Render HTML
    generated_date = generated_on or date.today()
    output.parent.mkdir(parents=True, exist_ok=True)
    rendered_email = render_email_html(start, end, tldr_items, section_items)
    rendered_email = _post_process_html(rendered_email)
    output.write_text(rendered_email, encoding="utf-8")
    print(f"Generated output {output} for {start.isoformat()} to {end.isoformat()}")

    # 10. Archive + SharePoint
    archive_out: Optional[Path] = None
    if write_archive_copy:
        archive_out = archive_output_path(output, generated_date)
        if archive_out.resolve() != output.resolve():
            archive_out.parent.mkdir(parents=True, exist_ok=True)
            archive_out.write_text(rendered_email, encoding="utf-8")
            print(f"Generated archive copy {archive_out}")

    if publish_to_sharepoint_sync:
        publish_dir = DEFAULT_PUBLISH_DIR
        if publish_dir.exists():
            publish_latest = publish_dir / DEFAULT_PUBLISH_FILENAME
            publish_latest.parent.mkdir(parents=True, exist_ok=True)
            publish_latest.write_text(rendered_email, encoding="utf-8")
            print(f"Published latest to synced SharePoint folder {publish_latest}")

            if archive_out:
                published_archive = publish_archive_path(generated_date)
                if published_archive.resolve() != archive_out.resolve():
                    published_archive.parent.mkdir(parents=True, exist_ok=True)
                    published_archive.write_text(rendered_email, encoding="utf-8")
                    print(f"Published archive to synced SharePoint folder {published_archive}")
        else:
            print(
                f"Skipped synced SharePoint publish; folder not found: {publish_dir}",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the AI weekly digest (V7 — standalone, AI-enhanced)."
    )
    parser.add_argument("--start", help="Coverage start date YYYY-MM-DD.")
    parser.add_argument("--end", help="Coverage end date YYYY-MM-DD.")
    parser.add_argument(
        "--output",
        default=DEFAULT_OUTPUT,
        help=f"Output HTML file. Defaults to {DEFAULT_OUTPUT}.",
    )
    parser.add_argument("--no-archive", dest="no_archive", action="store_true")
    parser.add_argument("--no-publish", action="store_true")
    args = parser.parse_args(argv)

    if args.start or args.end:
        if not args.start or not args.end:
            parser.error("--start and --end must be provided together")
        start = parse_iso_date(args.start)
        end = parse_iso_date(args.end)
    else:
        start, end = rolling_seven_day_window()

    if start > end:
        parser.error("--start must be on or before --end")

    generate(
        start,
        end,
        Path(args.output),
        write_archive_copy=not args.no_archive,
        publish_to_sharepoint_sync=not args.no_publish,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
