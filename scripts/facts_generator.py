#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Facts Autopost (KIBER-style) — адаптировано под оригинальный Groq API
+ публикация в Telegram и ВКонтакте
- Модель openai/gpt-oss-120b (доступна через Groq)
- Клиент Groq (синхронный, вызывается через asyncio.to_thread)

ИСПРАВЛЕНО (обрезка постов на полуслове):
- max_tokens увеличен: gpt-oss — reasoning-модель, её рассуждения съедают
  лимит токенов, и видимый ответ обрывался. Добавлен reasoning_effort="low".
- Проверяется finish_reason: ответ, оборванный по лимиту ("length"),
  больше не публикуется — делается повтор с бОльшим лимитом.
- Слишком длинный пост сначала просим модель сократить, а не режем.
- smart_clip режет только по концу предложения и никогда по середине слова;
  если корректно обрезать нельзя — пост пропускается.
- Перед публикацией проверяется, что пост заканчивается законченной фразой.
- uid статьи считается через md5 (hash() в Python меняется между запусками).
"""

import os
import json
import asyncio
import random
import re
import time
import hashlib
import logging
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Optional, List, Set, Tuple
from urllib.parse import urlparse, urljoin
from collections import Counter

import aiohttp
from bs4 import BeautifulSoup
from groq import Groq

# ===== Настройка логирования =====
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("FactsBot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp").setLevel(logging.WARNING)

# ===== Переменные окружения =====
def get_env(name: str) -> str:
    val = os.getenv(name)
    if not val:
        logger.error(f"❌ Missing env: {name}")
        raise SystemExit(1)
    return val

GROQ_API_KEY       = get_env("GROQ_API_KEY")
TELEGRAM_BOT_TOKEN = get_env("TELEGRAM_BOT_TOKEN")
CHANNEL_ID         = get_env("CHANNEL_ID")

# === ВК: опциональные переменные ===
VK_TOKEN    = os.getenv("VK_TOKEN", "").strip()
VK_GROUP_ID = os.getenv("VK_GROUP_ID", "").strip()

if VK_TOKEN and VK_GROUP_ID:
    if not VK_GROUP_ID.startswith("-"):
        VK_GROUP_ID = f"-{VK_GROUP_ID}"
    logger.info(f"✅ VK enabled for group {VK_GROUP_ID}")
else:
    logger.info("ℹ️ VK disabled (VK_TOKEN / VK_GROUP_ID not set)")

# ===== Кеширование =====
CACHE_DIR = os.getenv("CACHE_DIR", "cache_facts")
os.makedirs(CACHE_DIR, exist_ok=True)

STATE_FILE       = os.path.join(CACHE_DIR, "facts_state.json")
GROQ_BUDGET_FILE = os.path.join(CACHE_DIR, "facts_groq_budget.json")
FACTS_LINKS_FILE = "facts_links_clean.txt"

# ===== Настройки =====
HTTP_TIMEOUT            = aiohttp.ClientTimeout(total=30)
MAX_POSTS_PER_RUN       = 1
MAX_ATTEMPTS            = 30

RECENT_POSTS_CHECK          = 20
RECENT_SIMILARITY_THRESHOLD = 0.35
MIN_TOPIC_DIVERSITY         = 3
PROMPT_RECENT_HEADLINES     = 30   # сколько тем показываем модели как «уже было»
THEME_RECENT_POSTS          = 40   # глубина окна проверки повтора темы

MAX_ARTICLE_CHARS = 2500
MIN_ARTICLE_CHARS = 300

MAX_POST_LEN = 900
MIN_POST_LEN = 250

# Лимиты токенов на ответ. Для reasoning-модели сюда входят и рассуждения,
# поэтому 700 было слишком мало — текст обрывался.
GEN_MAX_TOKENS_STEPS = [2000, 4000]   # первая попытка, повтор при обрыве
SHORTEN_MAX_TOKENS   = 2000
REASONING_EFFORT     = "low"          # low / medium / high

# ===== Модель =====
@dataclass
class ModelConfig:
    name: str
    rpm: int
    tpm: int
    daily_tokens: int
    priority: int

MODELS = {
    "main": ModelConfig(
        name="openai/gpt-oss-120b",
        rpm=30,
        tpm=6000,
        daily_tokens=100000,
        priority=1
    ),
}

# ===== Бюджет =====
class GroqBudget:
    def __init__(self, path: str):
        self.state_file = path
        self.data = self._load()

    def _load(self) -> dict:
        default = {
            "daily_tokens":      {},
            "last_reset":        time.strftime("%Y-%m-%d"),
            "last_request_time": {},
            "request_count":     {},
            "minute_start":      {},
        }
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if saved.get("last_reset") != time.strftime("%Y-%m-%d"):
                        logger.info("🔄 New day — reset limits")
                        saved["daily_tokens"] = {}
                        saved["last_reset"]   = time.strftime("%Y-%m-%d")
                    default.update(saved)
            except Exception:
                pass
        return default

    def save(self):
        try:
            with open(self.state_file, "w", encoding="utf-8") as f:
                json.dump(self.data, f)
        except Exception:
            pass

    def add_tokens(self, model: str, tokens: int):
        self.data["daily_tokens"][model] = self.data["daily_tokens"].get(model, 0) + tokens
        self.save()

    def can_use_model(self, model_key: str) -> bool:
        if model_key not in MODELS:
            return False
        cfg  = MODELS[model_key]
        used = self.data["daily_tokens"].get(cfg.name, 0)
        return (cfg.daily_tokens - used) > (cfg.daily_tokens * 0.05)

    async def wait_for_rate_limit(self, model_key: str):
        cfg   = MODELS[model_key]
        model = cfg.name
        now   = time.time()

        if now - self.data["minute_start"].get(model, 0) > 60:
            self.data["minute_start"][model]   = now
            self.data["request_count"][model]  = 0

        if self.data["request_count"].get(model, 0) >= cfg.rpm - 2:
            wait = 60 - (now - self.data["minute_start"][model]) + 1
            logger.info(f"⏳ RPM limit ({model_key}). Waiting {wait:.1f}s")
            await asyncio.sleep(wait)
            self.data["minute_start"][model]  = time.time()
            self.data["request_count"][model] = 0

        last = self.data["last_request_time"].get(model, 0)
        if now - last < 2:
            await asyncio.sleep(2)

        self.data["request_count"][model]     = self.data["request_count"].get(model, 0) + 1
        self.data["last_request_time"][model] = time.time()
        self.save()

budget = GroqBudget(GROQ_BUDGET_FILE)
groq_client = Groq(api_key=GROQ_API_KEY)

async def check_groq_key():
    try:
        await asyncio.to_thread(
            lambda: groq_client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=50,
            )
        )
        logger.info("✅ Groq API key and model are valid")
    except Exception as e:
        logger.error(f"❌ Groq API key check failed: {e}")
        raise SystemExit(1)

# ===== Состояние =====
@dataclass
class FactItem:
    url:   str
    title: str
    text:  str
    uid:   str

def make_uid(url: str) -> str:
    # hash() в Python рандомизирован между запусками, md5 — стабилен
    normalized = url.split('?')[0].split('#')[0].rstrip('/')
    return "fact_" + hashlib.md5(normalized.encode("utf-8")).hexdigest()[:12]

class FactsState:
    def __init__(self, path: str):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {
            "posted_ids": [],
            "posts":      [],
            "topics":     [],
            "posted_urls": [],
        }

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
        except Exception:
            pass

    def is_posted(self, uid: str) -> bool:
        return uid in self.data["posted_ids"]

    def is_url_posted(self, url: str) -> bool:
        normalized = url.split('?')[0].split('#')[0].rstrip('/')
        for posted_url in self.data.get("posted_urls", []):
            if normalized == posted_url.split('?')[0].split('#')[0].rstrip('/'):
                return True
        return False

    def mark_used(self, uid: str, url: str):
        """Помечает статью как обработанную (без добавления в опубликованные)."""
        if uid not in self.data["posted_ids"]:
            self.data["posted_ids"].append(uid)
        self.data["posted_ids"] = self.data["posted_ids"][-500:]

        normalized_url = url.split('?')[0].split('#')[0].rstrip('/')
        if "posted_urls" not in self.data:
            self.data["posted_urls"] = []
        if normalized_url not in self.data["posted_urls"]:
            self.data["posted_urls"].append(normalized_url)
        self.data["posted_urls"] = self.data["posted_urls"][-500:]
        self.save()

    def mark_posted(self, uid: str, url: str, title: str, text: str, topic: str,
                    headline: str = "", post_text: str = ""):
        self.mark_used(uid, url)
        self.data["posts"].append({
            "title": title,
            "text": text,
            "topic": topic,
            "headline": headline,
            "post": post_text,
        })
        self.data["posts"] = self.data["posts"][-500:]
        self.data["topics"].append(topic)
        self.data["topics"] = self.data["topics"][-100:]
        self.save()

    def _similarity(self, a: str, b: str) -> float:
        return combined_similarity(a, b)

    def _post_keywords(self, p: dict) -> Set[str]:
        """Ключевые слова поста. Для старых записей (без headline/post) —
        по тексту статьи: она и задавала тему."""
        if p.get("headline") or p.get("post"):
            return theme_keywords(f"{p.get('headline', '')} {p.get('post', '')}")
        return theme_keywords(p.get("text", "")[:900])

    def recent_headlines(self, n: int = PROMPT_RECENT_HEADLINES) -> List[str]:
        out = []
        for p in self.data["posts"][-n:]:
            h = (p.get("headline") or "").strip()
            if not h:
                # legacy-запись: первая осмысленная строка статьи
                for line in (p.get("text") or "").split("\n"):
                    line = line.strip()
                    if len(line) >= 30 and not looks_like_junk_article(line):
                        h = line[:120]
                        break
            if not h:
                continue
            h = re.sub(r"\s+", " ", h).strip()
            if h and not looks_like_junk_article(h):
                out.append(h)
        return out

    def is_duplicate(self, title: str, text: str) -> bool:
        norm = re.sub(r"\s+", " ", (title or "").lower()).strip()
        for p in self.data["posts"][-100:]:
            h = re.sub(r"\s+", " ", (p.get("headline") or "").lower()).strip()
            if h and h == norm:
                return True
        return False

    def is_too_similar_to_recent(self, title: str, text: str) -> bool:
        recent = self.data["posts"][-RECENT_POSTS_CHECK:]
        for p in recent:
            sim = self._similarity(text, p.get("post") or p.get("text", ""))
            if sim >= RECENT_SIMILARITY_THRESHOLD:
                logger.info(f"🔁 Similar to recent post: sim={sim:.2f}")
                return True
        return False

    def is_repeated_theme(self, headline: str, post_text: str,
                          recent_n: int = THEME_RECENT_POSTS) -> bool:
        """Проверка, что это буквально тот же сюжет, а не просто смежные слова.

        Повтором считается только:
        1) совпадение по смысловому кластеру (фрактал, коллайдер, чёрная дыра…) — то же явление;
        2) почти одинаковый заголовок (similarity >= 0.6) с одним из недавних постов.

        Общие слова вроде «возник», «нибуд», «част» поводом пропускать пост НЕ являются:
        тема считается новой, если факт в ней другой.
        """
        kws = theme_keywords(f"{headline} {post_text}")
        if not kws:
            return False
        norm_h = re.sub(r"\s+", " ", (headline or "").lower()).strip()
        recent = self.data["posts"][-recent_n:]
        for p in recent:
            pk = self._post_keywords(p)
            if not pk:
                continue
            inter = pk & kws
            strong = [w for w in inter if w.startswith("кластер:")]
            if strong:
                logger.info(f"🔁 Тема уже выходила (кластер: {strong[:3]})")
                return True
            ph = re.sub(r"\s+", " ", (p.get("headline") or "").lower()).strip()
            if norm_h and ph and combined_similarity(norm_h, ph) >= 0.6:
                logger.info(f"🔁 Тема уже выходила (похожий заголовок: {ph[:80]})")
                return True
        return False

    def needs_diversity(self) -> Optional[str]:
        recent = self.data["topics"][-RECENT_POSTS_CHECK:]
        if not recent:
            return None
        counts = Counter(recent)
        if len(counts) < MIN_TOPIC_DIVERSITY:
            topic, count = counts.most_common(1)[0]
            if count >= RECENT_POSTS_CHECK * 0.5:
                logger.info(f"⚠️ Dominant topic '{topic}' in recent posts ({count})")
                return topic
        return None

    def get_recent_topics_stats(self) -> dict:
        return dict(Counter(self.data["topics"][-20:]))

state = FactsState(STATE_FILE)

# ===== Утилиты для сравнения текстов =====
STOP_WORDS = {
    "что","это","как","для","или","при","так","все","они","был","она","его","её","он",
    "мы","вы","но","да","нет","уже","ещё","даже","если","тоже","есть","очень","ведь",
    "себя","свой","своя","своё","свои","тот","эта","этот","не","ни","же","бы","по","до",
    "из","без","над","под","через","между","после","перед","среди","когда","который",
    "которая","которое","которые","можно","нужно","должен","может","будет","были",
    "быть","стало","стал","одно","один","одна","раз","два","три","лет","год",
}

EN_STOP_WORDS = {
    "about", "after", "again", "against", "also", "among", "another", "because", "been", "before",
    "being", "between", "both", "could", "did", "does", "doing", "during", "each", "every", "from",
    "further", "have", "having", "here", "into", "itself", "more", "most", "much", "must", "only",
    "other", "over", "same", "should", "some", "such", "than", "that", "their", "them", "then",
    "there", "these", "they", "this", "those", "through", "under", "until", "very", "were", "what",
    "when", "where", "which", "while", "will", "with", "would", "your", "years", "year", "many",
    "much", "used", "using", "first", "found", "study", "studies", "researchers", "research",
    "scientists", "people", "time", "times", "made", "make", "into", "most", "new", "now",
}

# Служебные слова, которые встречаются в каждом втором посте и не являются темой
THEME_STOP_WORDS = {
    "учёны", "учены", "иссле", "команд", "резуль", "вперв", "около", "более", "менее", "всего",
    "может", "могут", "после", "через", "также", "тогда", "своих", "котор", "этого", "своей",
    "вмест", "кроме", "всех", "среди", "проце", "поэто", "приме", "когда", "того", "этом",
    "расск", "получ", "показа", "выясн", "обнаруж", "оказал", "являе", "состав", "помощ",
    "ученые", "специ", "экспе", "работ", "автор", "сообщ", "данны", "инфор", "решен", "нашли",
    "произв", "извест", "говори", "счита", "ответ", "вопрос", "людей", "челов", "жизни",
    "назад", "тысяч", "проце", "около", "годах", "годы", "конце",
}

def _stem(word: str) -> str:
    s = word[:6]
    return s.rstrip("аеиоуыяюьйaeiouy")

THEME_CANON = [
    (r"\b(фрактал|мандельброт|серпинск|коха|снежинк|fractal|mandelbrot)", "кластер:фрактал"),
    (r"\b(альцгейм|деменц|бляшк|amyloid)", "кластер:альцгеймер"),
    (r"\b(озон)", "кластер:озон"),
    (r"\b(мантия|тектони|землетряс|сейсм)", "кластер:сейсмо"),
    (r"\b(графен|graphene)", "кластер:графен"),
    (r"\b(коллайдер|lhc|адронн)", "кластер:коллайдер"),
    (r"\b(чёрн[а-я]* дыр|черн[а-я]* дыр|black hole)", "кластер:чёрная дыра"),
    (r"\b(транспорт|перевозк)", "кластер:перевозка"),
]

def theme_keywords(text: str) -> Set[str]:
    """Ключевые слова темы: нормализация + грубый стемминг (ru/en) + синонимы."""
    t = text.lower()
    out: Set[str] = set()
    for pat, canon in THEME_CANON:
        if re.search(pat, t):
            out.add(canon)
    t = re.sub(r"[^a-zа-я0-9ё]+", " ", t)
    for w in t.split():
        if len(w) < 5 or w in STOP_WORDS or w in EN_STOP_WORDS:
            continue
        st = _stem(w)
        if len(st) < 4 or st in THEME_STOP_WORDS:
            continue
        out.add(st)
    return out

def normalize_text(s: str) -> Set[str]:
    s = s.lower()
    s = re.sub(r"[^a-zа-я0-9ё]+", " ", s)
    words = [w for w in s.split() if len(w) > 3 and w not in STOP_WORDS]
    return set(words)

def get_bigrams(s: str) -> Set[Tuple[str, str]]:
    words = sorted(normalize_text(s))
    if len(words) < 2:
        return set()
    return {(words[i], words[i+1]) for i in range(len(words)-1)}

def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0

def jaccard_similarity(a: str, b: str) -> float:
    return jaccard(normalize_text(a), normalize_text(b))

def bigram_jaccard(a: str, b: str) -> float:
    ba = get_bigrams(a)
    bb = get_bigrams(b)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    union = len(ba | bb)
    return inter / union if union else 0.0

def combined_similarity(a: str, b: str) -> float:
    return 0.6 * jaccard_similarity(a, b) + 0.4 * bigram_jaccard(a, b)

TOPIC_PATTERNS = [
    ("math",    r"\b(фрактал|мандельброт|серпинск|коха|геометр|математ|тополог|теорем|числ|fractal|mandelbrot|geometry|mathemat|topolog|theorem)"),
    ("brain",   r"\b(мозг|нейрон|памят|психик|психолог|сознан|brain|neuron|memory|cognit|psycholog)"),
    ("habits",  r"\b(привычк|мотивац|продуктивн|habit|productiv|motivat)"),
    ("space",   r"\b(космо|планет|звезд|галактик|марс|венер|спутник|комет|астроном|телескоп|лун[аеы]|space|planet|galax|star|astronom|telescop|nasa|orbit)"),
    ("history", r"\b(рим|египет|фараон|импери|царь|царя|археолог|древн|истори|средневек|античност|history|ancient|roman|medieval|archaeolog|emperor|century)"),
    ("health",  r"\b(диабет|сердц|здоров|диет|ожирен|болезн|иммун|вирус|вакцин|рака|опухол|health|disease|immun|vaccin|cancer|heart)"),
    ("nature",  r"\b(животн|природ|эволюц|биолог|растен|океан|климат|слон|кит|птиц|акул|насеком|animal|nature|evolut|biolog|plant|ocean|climate|species)"),
    ("tech",    r"\b(нейросет|искусственн|робот|компьютер|интернет|алгоритм|квантов|технолог|изобрет|ai|robot|computer|algorithm|quantum|technolog|invent|internet)"),
    ("food",    r"\b(кофе|чай|сахар|еда|еды|продукт|кухн|рецепт|food|coffee|tea|sugar|recipe)"),
    ("physics", r"\b(физик|частиц|атом|лазер|магнит|коллайдер|ускорител|physics|particle|laser|magnet|accelerator)"),
]

def extract_topic(text: str) -> str:
    t = text.lower()
    for name, pat in TOPIC_PATTERNS:
        if re.search(pat, t):
            return name
    return "other"

# ===== Бан-листы =====
BANNED_PHRASES = [
    "проливает новый свет", "мы можем глубже понять эпоху", "это открывает дискуссию",
    "позволяет лучше понять наши корни", "это важно для нашего благополучия",
    "новые данные показывают", "это поднимает важные вопросы", "в наши дни это особенно актуально",
    "в современном мире", "как показывают исследования", "это меняет картину",
    "по-честному, это меняет картинку", "это важно для нас всех", "это заставляет задуматься о многом",
    "это открывает новые горизонты", "сложно переоценить важность", "нельзя недооценивать",
    "это касается каждого из нас", "мы все сталкиваемся с этим", "меняет наше понимание",
    "загугли", "если хочешь копнуть глубже", "если хочешь узнать больше", "узнай больше в интернете",
    "копнуть глубже", "начни интересоваться новостями", "обращай внимание на открытия последних лет",
    "следи за новостями", "будь в курсе последних открытий", "подписывайся", "поделись с друзьями",
    "расскажи друзьям", "публикует исследования", "освещает последние открытия",
    "независимый журнал", "делает науку доступной", "теперь ты можешь", "теперь любой может",
    "был ли у тебя опыт",
]

BANNED_TOPICS = [
    "международный суд", "международного суда", "международный уголовный суд",
    "геноцид", "этническая чистка", "военное преступление", "военные преступления",
    "санкции", "резолюция", "оон", "united nations", "icc", "icj",
    "палестин", "израиль", "сектор газа", "газе", "холокост",
    "этнический конфликт", "референдум", "выборы", "парламент", "президент",
    "верховный суд", "supreme court", "human rights watch", "amnesty international",
]

TITLE_BAN = re.compile(r"^(мозг вскипает|мозг взрывается|что ты не знал)", re.IGNORECASE)

def contains_banned_phrases(text: str) -> bool:
    lower = text.lower()
    for p in BANNED_PHRASES:
        if p in lower:
            logger.info(f"🚫 Banned phrase: {p}")
            return True
    return False

def has_banned_title(text: str) -> bool:
    first = text.strip().split("\n", 1)[0].lower()
    if TITLE_BAN.search(first):
        logger.info(f"🚫 Banned title: {first}")
        return True
    return False

def is_banned_topic(text: str) -> bool:
    lower = text.lower()
    for w in BANNED_TOPICS:
        if w in lower:
            logger.info(f"🚫 Banned topic keyword: {w}")
            return True
    return False

def has_strong_fact(text: str) -> bool:
    t = text.lower()
    has_year = bool(re.search(r"\b(1[0-9]{3}|20[0-9]{2})\b|веке|году", t))
    has_number = bool(re.search(
        r"\b\d+([.,]\d+)?\s*(км|метр|тонн|процент|%|раз|млн|млрд|тысяч|человек|лет|дней|часов|градус|мг|кг|литр)",
        t
    ))
    has_science = bool(re.search(
        r"(учёные|ученые|исследовател|исследование|открыли|обнаружили|доказали|эксперимент|анализ)",
        t, re.IGNORECASE
    ))
    has_unique = bool(re.search(
        r"(единственн|уникальн|редк|необычн|странн|удивительн|впервые|первый)",
        t, re.IGNORECASE
    ))
    has_action = bool(re.search(
        r"(показал|выяснил|обнаружил|нашл|измерил|увеличил|снизил|зафиксировал|доказал|"
        r"установил|выявил|подтвердил|определил|может|способен|умеет|создает|производит|"
        r"достигает|превышает|содержит)",
        t, re.IGNORECASE
    ))
    score = sum([has_year, has_number, has_science, has_unique, has_action])
    logger.info(f"Fact strength: year={has_year}, num={has_number}, "
                f"sci={has_science}, unique={has_unique}, action={has_action} (score={score}/5)")
    return score >= 1

def looks_like_announcement(text: str) -> bool:
    if len(text) < MIN_POST_LEN:
        return True
    sentences = re.split(r"[.!?]+", text)
    sentences = [s.strip() for s in sentences if s.strip()]
    if len(sentences) < 3:
        return True
    return False

def normalize_blank_lines(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [l.rstrip() for l in text.split("\n")]
    return "\n".join(lines)

# ===== Законченность текста и аккуратная обрезка =====
# Конец предложения: . ! ? … (возможно несколько) + закрывающие кавычки/скобки
SENT_END_RE = re.compile(r"[.!?…]+[»\"')]*")
END_CHARS = set(".!?…»\")")

def _strip_trailing_decor(text: str) -> str:
    """Убирает хвостовые эмодзи, символы, пробелы и служебные юникод-символы."""
    s = text.rstrip()
    while s:
        cat = unicodedata.category(s[-1])
        if s[-1].isspace() or cat[0] in ("S", "C") or cat == "Mn":
            s = s[:-1]
        else:
            break
    return s

def is_complete_ending(text: str) -> bool:
    """True, если текст заканчивается законченной фразой (с учётом эмодзи в конце)."""
    s = _strip_trailing_decor(text)
    return bool(s) and s[-1] in END_CHARS

def _sentence_ends(text: str) -> List[int]:
    """Позиции концов предложений. Точка в «3.5» концом не считается."""
    ends = []
    for m in SENT_END_RE.finditer(text):
        e = m.end()
        if e == len(text) or text[e].isspace():
            ends.append(e)
    return ends

def smart_clip(post: str, limit: int = MAX_POST_LEN, min_cut: int = MIN_POST_LEN) -> Optional[str]:
    """Обрезает только по концу предложения. Если так нельзя — возвращает None
    (лучше пропустить пост, чем опубликовать оборванный)."""
    if len(post) <= limit:
        return post
    ends = [e for e in _sentence_ends(post) if min_cut <= e <= limit]
    if not ends:
        logger.info("✂️ Can't clip on a sentence boundary — skip")
        return None
    cut = ends[-1]
    logger.info(f"✂️ Smart clip at {cut}")
    return post[:cut].rstrip()

def trim_incomplete_tail(post: str, min_len: int = MIN_POST_LEN) -> Optional[str]:
    """Если текст оборван — отрезает недописанный хвост до последнего законченного предложения."""
    if is_complete_ending(post):
        return post
    ends = [e for e in _sentence_ends(post) if e >= min_len]
    if not ends:
        return None
    logger.info(f"✂️ Removed unfinished tail ({len(post) - ends[-1]} chars)")
    return post[:ends[-1]].rstrip()

def generate_hashtags(post_text: str) -> str:
    topic = extract_topic(post_text)
    base_tags = []

    if topic == "brain":
        base_tags = ["#мозг", "#психология", "#нейронаука"]
    elif topic == "habits":
        base_tags = ["#привычки", "#психология", "#продуктивность"]
    elif topic == "space":
        base_tags = ["#космос", "#астрономия", "#наука"]
    elif topic == "history":
        base_tags = ["#история", "#наука"]
    elif topic == "health":
        base_tags = ["#здоровье", "#наука"]
    elif topic == "nature":
        base_tags = ["#природа", "#биология", "#наука"]
    elif topic == "math":
        base_tags = ["#математика", "#наука"]
    elif topic == "tech":
        base_tags = ["#технологии", "#наука"]
    elif topic == "food":
        base_tags = ["#еда", "#наука"]
    elif topic == "physics":
        base_tags = ["#физика", "#наука"]
    else:
        base_tags = ["#наука", "#факты"]

    extra = []
    t = post_text.lower()
    if "эксперимент" in t or "исследован" in t:
        extra.append("#эксперименты")
    if "процент" in t or "%" in t:
        extra.append("#статистика")
    if "учёные" in t or "ученые" in t:
        extra.append("#ученые")

    tags = base_tags + extra
    seen = set()
    uniq = []
    for tag in tags:
        if tag not in seen:
            seen.add(tag)
            uniq.append(tag)
    if len(uniq) > 4:
        uniq = uniq[:4]
    return " ".join(uniq)

# ===== Загрузка ссылок =====
def load_links() -> List[str]:
    if not os.path.exists(FACTS_LINKS_FILE):
        logger.error(f"No links file: {FACTS_LINKS_FILE}")
        return []
    out = []
    with open(FACTS_LINKS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not line.startswith(("http://", "https://")):
                logger.warning(f"⚠️ Skipping invalid URL (not http): {line}")
                continue
            out.append(line)
    logger.info(f"📚 Loaded {len(out)} source links")
    return out

BANNED_DOMAINS = [
    "icj-cij.org", "icc-cpi.int", "un.org", "hrw.org", "amnesty.org",
    "theguardian.com/world", "nytimes.com/section/opinion", "vox.com", "lawfareblog.com",
    "justsecurity.org", "brookings.edu", "brennancenter.org",
]

def is_root(url: str) -> bool:
    p = urlparse(url)
    return p.path in ("", "/") and not p.query and not p.fragment

# ===== HTTP с повторными попытками =====
async def http_get_with_retry(session: aiohttp.ClientSession, url: str, retries: int = 3) -> Optional[str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.8,en-US;q=0.5,en;q=0.3",
    }
    for attempt in range(retries):
        try:
            async with session.get(url, headers=headers, timeout=HTTP_TIMEOUT) as resp:
                if resp.status == 200:
                    return await resp.text()
                elif resp.status in (429, 500, 502, 503, 504):
                    wait = (2 ** attempt) + random.random()
                    logger.info(f"⏳ Retry {attempt+1}/{retries} for {url} after {wait:.1f}s (status {resp.status})")
                    await asyncio.sleep(wait)
                    continue
                else:
                    logger.info(f"HTTP {resp.status} for {url}")
                    return None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.info(f"Request error {url}: {e}, retry {attempt+1}")
            await asyncio.sleep(2 ** attempt)
    logger.info(f"❌ Failed to fetch {url} after {retries} attempts")
    return None

# ===== Извлечение текста =====
JUNK_ARTICLE_PATTERNS = [
    "become a subscribing member", "every print subscription comes with full digital access",
    "this is a human-written story voiced by ai", "please indicate which",
    "advent calendar of history puzzles", "this page contains content provided by riddle",
    "we ask for your permission before anything is loaded", "add us on google",
    "never miss a story that brings joy", "this article is an excerpt from atomic habits",
    "для просмотра анимации необходимо включить javascript",
    "вы сможете увидеть эту публикацию в личном кабинете",
    "щелкните мышью по объектам на плакате", "расписание работы коллайдера",
    "подпишитесь на наш канал", "зарегистрируйтесь чтобы читать",
]

def looks_like_junk_article(text: str) -> bool:
    """Отсев страниц-заглушек: подписки, «включите JavaScript», опросы, реклама."""
    head = text[:600].lower()
    if any(p in head for p in JUNK_ARTICLE_PATTERNS):
        return True
    full = text.lower()
    hits = sum(1 for p in JUNK_ARTICLE_PATTERNS if p in full)
    return hits >= 2

def extract_article_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup(["script", "style", "nav", "footer", "header"]):
        script.decompose()
    paragraphs = []
    for p in soup.find_all("p"):
        text = p.get_text(" ", strip=True)
        if len(text) > 30:
            paragraphs.append(text)
    text = "\n".join(paragraphs)
    if len(text) > MAX_ARTICLE_CHARS:
        # режем исходник тоже по концу предложения, чтобы модель не получала обрывок
        clipped = text[:MAX_ARTICLE_CHARS]
        ends = _sentence_ends(clipped)
        if ends and ends[-1] > MAX_ARTICLE_CHARS // 2:
            clipped = clipped[:ends[-1]]
        text = clipped
    return text

def extract_article_links(base_url: str, html: str) -> List[str]:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/"):
            href = urljoin(base_url, href)
        if any(x in href for x in ["/article", "/news", "/story", "/202", "/post", "/science", "/history", "/space"]):
            links.append(href)
    seen = set()
    out = []
    for l in links:
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out[:20]

# ===== RSS-ленты: свежие статьи без парсинга главных страниц =====
RSS_FEEDS = [
    "https://www.sciencedaily.com/rss/all.xml",
    "https://www.sciencenews.org/feed",
    "https://www.livescience.com/feeds/all",
    "https://www.smithsonianmag.com/rss/latest_articles/",
    "https://www.archaeology.org/feed",
    "https://www.mentalfloss.com/feeds/all.rss",
    "https://www.space.com/feeds/all",
    "https://science.nasa.gov/feed/",
    "https://www.popularmechanics.com/rss/all.xml/",
    "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    "https://www.historyextra.com/feed/",
    "https://nplus1.ru/rss",
    "https://elementy.ru/rss/news",
    "https://naked-science.ru/rss",
    "https://postnauka.ru/rss",
    "https://www.snexplores.org/feed",
    "https://greatergood.berkeley.edu/rss",
]

async def fetch_rss_links(session: aiohttp.ClientSession, feed_url: str) -> List[str]:
    """Возвращает ссылки на статьи из RSS/Atom-ленты."""
    data = await http_get_with_retry(session, feed_url, retries=2)
    if not data:
        return []
    raw = data.encode("utf-8", "ignore") if isinstance(data, str) else data
    # Не HTML-страница вместо ленты (например, auth-controller / блокировка)
    head = raw[:512].lstrip().lower()
    if head and not (head.startswith(b"<?xml") or head.startswith(b"<rss")
                    or head.startswith(b"<feed") or b"<rss" in head or b"<feed" in head):
        logger.info(f"RSS skip (not xml): {feed_url}")
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        # Толерантный ремонт: NASA отдаёт атрибуты склеенными без пробела
        # (`...apod/"xmlns:media="...`), плюс вырезаем запрещённые в XML
        # управляющие символы. Повторяем разбор один раз.
        repaired = re.sub(rb'"(?=[A-Za-z_][\w.:-]*=)', b'" ', raw)
        repaired = re.sub(rb'[\x00-\x08\x0b\x0c\x0e-\x1f]', b'', repaired)
        try:
            root = ET.fromstring(repaired)
        except Exception as e:
            logger.info(f"RSS parse error {feed_url}: {e}")
            return []
    except Exception as e:
        logger.info(f"RSS parse error {feed_url}: {e}")
        return []
    out: List[str] = []
    for el in root.iter():
        tag = el.tag.split("}")[-1].lower()
        link = None
        if tag == "link":
            href = (el.attrib.get("href") or "").strip()
            text = (el.text or "").strip()
            if href.startswith(("http://", "https://")):
                link = href
            elif text.startswith(("http://", "https://")):
                link = text
        if link and link not in out:
            low = link.lower()
            # не берём ссылки на саму ленту/соседние фиды — только статьи
            if (low.endswith((".xml", ".rss", "/feed", "/feed/", "/rss", "/rss/"))
                    or "/rss/" in low or low.rstrip("/") == feed_url.lower().rstrip("/")
                    or urlparse(link).path in ("", "/")):
                continue
            out.append(link)
        if len(out) >= 40:
            break
    return out

async def collect_rss_candidates(session: aiohttp.ClientSession) -> List[str]:
    """Собирает ссылки из всех RSS-лент, отбрасывая уже опубликованные."""
    results = await asyncio.gather(
        *(fetch_rss_links(session, f) for f in RSS_FEEDS), return_exceptions=True
    )
    links: List[str] = []
    seen = set()
    for res in results:
        if isinstance(res, Exception) or not res:
            continue
        for url in res:
            if url in seen:
                continue
            seen.add(url)
            if state.is_url_posted(url) or state.is_posted(make_uid(url)):
                continue
            links.append(url)
    logger.info(f"📰 RSS: {len(links)} свежих ссылок")
    return links

# ===== Получение статьи из источника =====
async def fetch_article_from_source(session: aiohttp.ClientSession, url: str) -> Optional[FactItem]:
    if any(bad in url for bad in BANNED_DOMAINS):
        logger.info(f"Skip banned domain: {url}")
        return None

    if not url.startswith(("http://", "https://")):
        logger.info(f"Skip invalid URL: {url}")
        return None

    logger.info(f"🌐 Fetch from {url}")
    html = await http_get_with_retry(session, url)
    if not html:
        return None

    await asyncio.sleep(random.uniform(1.0, 3.0))

    if is_root(url):
        links = extract_article_links(url, html)
        if not links:
            logger.info(f"No article links on {url}")
            return None
        random.shuffle(links)
        for art in links:
            if state.is_url_posted(art):
                continue
            uid = make_uid(art)
            if state.is_posted(uid):
                continue
            html2 = await http_get_with_retry(session, art)
            if not html2:
                continue
            text = extract_article_text(html2)
            if len(text) < MIN_ARTICLE_CHARS:
                continue
            if looks_like_junk_article(text):
                logger.info(f"Skip junk page: {art}")
                continue
            return FactItem(url=art, title=art, text=text, uid=uid)
        return None
    else:
        if state.is_url_posted(url):
            return None
        text = extract_article_text(html)
        if len(text) < MIN_ARTICLE_CHARS:
            logger.info(f"Too short article: {url}")
            return None
        if looks_like_junk_article(text):
            logger.info(f"Skip junk page: {url}")
            return None
        uid = make_uid(url)
        return FactItem(url=url, title=url, text=text, uid=uid)

# ===== Промпты для Groq =====
FACT_PROMPT = """
Ты пишешь пост для Telegram-канала «Что ты не знал».
Задача — рассказать ОДИН яркий научный или исторический факт по-человечески.

Формат:

1 строка — цепляющий заголовок + 1–2 эмодзи.
НЕ начинай с «Что ты не знал», «Мозг вскипает», «Мозг взрывается».

1 блок (2–3 предложения) — один конкретный факт из текста.
Желательно включить:
- год, диапазон лет, век или эпоху;
- хотя бы одно число, процент или измерение;
- кто и что сделал (исследователи, учёные, миссия, эксперимент, исторический персонаж);
- результат с глаголом (показали, обнаружили, измерили, выяснили и т.п.).

Фокус на реальном мире: космос, мозг, тело, привычки, история, техника, природа.
Если текст только про сайт/журнал/музей/портал — верни «SKIP».

пустая строка

2 блок (2–3 предложения) — простое объяснение, как это работает или почему так получается.
Разговорный тон, без пафоса.

пустая строка

3 блок (1–2 предложения) — практический вывод для читателя (что можно сделать/переосмыслить сегодня).
Без рекламы, без «подписывайся», без «загугли», без «следи за новостями».

пустая строка

Финал — один короткий вопрос читателю про личный опыт/восприятие (без политики и без новостей).
Пост ОБЯЗАТЕЛЬНО заканчивается этим вопросом со знаком «?». Каждое предложение должно быть законченным.

Жёстко запрещено:
- обсуждать текущую политику, войны, решения судов, санкции, права человека;
- оправдывать/обвинять страны, народы, религии;
- писать про «международный суд», «ООН», «санкции», «геноцид», «военные преступления»;
- звать читать сайт, новости, журнал, «узнать больше в интернете»;
- использовать клише: «проливает новый свет», «это поднимает важные вопросы» и т.п.

Если в тексте НЕТ конкретного факта/кейса — верни «SKIP».
Если текст про новости, политику, суды, санкции, права человека — верни «SKIP».

Темы, которые УЖЕ вышли в канале (не повторяй тот же самый факт и тот же сюжет):
{recent}

Если в статье ТОТ ЖЕ факт, что уже вышел, — верни «SKIP».
Если тема близкая, но в статье есть НОВЫЙ факт/число/случай — пиши про новый факт, не отказывайся.

Длина поста — строго 600–800 символов вместе с пробелами и эмодзи (абсолютный максимум 900).
Лучше короче, чем оборвать мысль. Верни только текст поста, без пояснений.

Исходный текст статьи:
{article}
"""

SHORTEN_PROMPT = """
Сократи этот пост для Telegram до 650–800 символов (вместе с пробелами и эмодзи).

Правила:
- сохрани заголовок с эмодзи, главный факт (числа, годы, кто что сделал), объяснение и вывод;
- сохрани структуру блоков с пустыми строками между ними;
- пост должен заканчиваться коротким вопросом читателю со знаком «?»;
- каждое предложение законченное, ничего не обрывай;
- не добавляй новых фактов.

Верни только текст поста, без пояснений.

Пост:
{post}
"""

# ===== Вызов Groq =====
async def groq_complete(prompt: str, max_tokens: int, temperature: float) -> Tuple[Optional[str], Optional[str]]:
    """Возвращает (текст, finish_reason). finish_reason == "length" означает обрыв по лимиту."""
    model_key = "main"
    if not budget.can_use_model(model_key):
        logger.warning("⚠️ Budget exhausted")
        return None, None

    cfg = MODELS[model_key]
    await budget.wait_for_rate_limit(model_key)

    kwargs = dict(
        model=cfg.name,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=0.9,
        reasoning_effort=REASONING_EFFORT,
    )

    try:
        try:
            resp = await asyncio.to_thread(lambda: groq_client.chat.completions.create(**kwargs))
        except TypeError:
            # старая версия SDK groq без reasoning_effort
            kwargs.pop("reasoning_effort", None)
            resp = await asyncio.to_thread(lambda: groq_client.chat.completions.create(**kwargs))

        choice  = resp.choices[0]
        content = (choice.message.content or "").strip()
        finish  = getattr(choice, "finish_reason", None)
        usage   = getattr(resp, "usage", None)
        tokens  = usage.total_tokens if usage else max_tokens
        budget.add_tokens(cfg.name, tokens)
        return content, finish
    except Exception as e:
        logger.error(f"Groq error: {e}")
        return None, None

async def call_groq_fact(item: FactItem) -> Optional[str]:
    recent = state.recent_headlines(PROMPT_RECENT_HEADLINES)
    recent_block = "\n".join(f"— {h}" for h in recent) if recent else "— (пока пусто)"
    prompt = FACT_PROMPT.format(article=item.text, recent=recent_block)
    for max_tok in GEN_MAX_TOKENS_STEPS:
        content, finish = await groq_complete(prompt, max_tok, temperature=0.9)
        if content is None:
            return None
        if finish == "length":
            logger.info(f"⚠️ Response cut by token limit ({max_tok}), retrying with more")
            continue
        return content
    logger.info("❌ Response still cut by token limit — skip")
    return None

async def shorten_post(post: str) -> Optional[str]:
    content, finish = await groq_complete(
        SHORTEN_PROMPT.format(post=post), SHORTEN_MAX_TOKENS, temperature=0.5
    )
    if not content or finish == "length":
        return None
    return normalize_blank_lines(content).strip()

async def finalize_length(post: str) -> Optional[str]:
    """Доводит пост до лимита длины, не обрывая мысль. None — если не получилось."""
    if len(post) <= MAX_POST_LEN:
        return post

    logger.info(f"Post too long ({len(post)}), asking model to shorten")
    short = await shorten_post(post)
    if short and MIN_POST_LEN <= len(short) <= MAX_POST_LEN and is_complete_ending(short):
        logger.info(f"✅ Shortened to {len(short)}")
        return short

    logger.info("Shortening failed, clipping on sentence boundary")
    return smart_clip(post)

# ===== Отправка в Telegram =====
async def send_to_telegram(session: aiohttp.ClientSession, text: str, url: str):
    text = normalize_blank_lines(text).strip()

    auto_tags = generate_hashtags(text)
    if auto_tags:
        full = f"{text}\n\n{auto_tags}\n\nИсточник: {url}"
    else:
        full = f"{text}\n\nИсточник: {url}"

    if len(full) > 4096:
        full = full[:4096]

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": CHANNEL_ID, "text": full}
    try:
        async with session.post(api_url, json=payload, timeout=HTTP_TIMEOUT) as resp:
            if resp.status >= 400:
                body = await resp.text()
                logger.error(f"Telegram HTTP {resp.status}: {body[:200]}")
            else:
                logger.info("✅ Posted to Telegram")
    except Exception as e:
        logger.error(f"Telegram error: {e}")

# ===== Публикация в группу ВК =====
async def send_to_vk(session: aiohttp.ClientSession, text: str, url: str):
    if not VK_TOKEN or not VK_GROUP_ID:
        return

    text = normalize_blank_lines(text).strip()

    auto_tags = generate_hashtags(text)
    if auto_tags:
        full = f"{text}\n\n{auto_tags}\n\nИсточник: {url}"
    else:
        full = f"{text}\n\nИсточник: {url}"

    # у wall.post лимит ~16000 символов, оставим запас
    if len(full) > 15000:
        full = full[:15000]

    api_url = "https://api.vk.com/method/wall.post"
    payload = {
        "owner_id":     VK_GROUP_ID,
        "from_group":   1,
        "message":      full,
        "access_token": VK_TOKEN,
        "v":            "5.199",
    }
    try:
        async with session.post(api_url, data=payload, timeout=HTTP_TIMEOUT) as resp:
            data = await resp.json(content_type=None)
            if "error" in data:
                logger.error(
                    f"VK error {data['error'].get('error_code')}: "
                    f"{data['error'].get('error_msg')}"
                )
            else:
                post_id = data.get("response", {}).get("post_id")
                logger.info(f"✅ Posted to VK (post_id={post_id})")
    except Exception as e:
        logger.error(f"VK request error: {e}")

# ===== Главная функция =====
async def main():
    logger.info("🚀 Starting Facts Autopost (Groq + Telegram + VK)")

    await check_groq_key()

    links = load_links()
    if not links:
        return

    random.shuffle(links)

    async with aiohttp.ClientSession() as session:
        items: List[FactItem] = []
        seen_uids: Set[str] = set()

        def add_item(it: Optional[FactItem]):
            if it and it.uid not in seen_uids and not state.is_posted(it.uid):
                seen_uids.add(it.uid)
                items.append(it)

        # 1) Свежие статьи из RSS-лент — основной источник
        rss_links = await collect_rss_candidates(session)
        random.shuffle(rss_links)
        for url in rss_links[:80]:
            if len(items) >= 30:
                break
            add_item(await fetch_article_from_source(session, url))

        # 2) Старые источники — добор, если из RSS не набралось
        if len(items) < 30:
            random.shuffle(links)
            for url in links:
                if len(items) >= 30:
                    break
                add_item(await fetch_article_from_source(session, url))

        logger.info(f"📦 Got {len(items)} candidate articles")

        if not items:
            logger.info("No candidate facts")
            return

        dominant = state.needs_diversity()
        if dominant:
            others = []
            same = []
            for it in items:
                t = extract_topic(it.text)
                if t == dominant:
                    same.append(it)
                else:
                    others.append(it)
            items = others + same
            logger.info(f"⚖️ Reordered items: {len(others)} other topics first")
        else:
            random.shuffle(items)

        posts_done = 0
        attempts = 0
        duplicates_skipped = 0
        rejected = 0

        def reject(it: FactItem, reason: str):
            nonlocal rejected
            logger.info(reason)
            state.mark_used(it.uid, it.url)
            rejected += 1

        for it in items:
            if posts_done >= MAX_POSTS_PER_RUN:
                break
            if attempts >= MAX_ATTEMPTS:
                logger.info("Max attempts reached")
                break

            attempts += 1
            logger.info(f"🔍 [{attempts}/{MAX_ATTEMPTS}] {it.url}")

            post_text = await call_groq_fact(it)
            if not post_text:
                reject(it, "No usable response from model")
                continue

            post_text = normalize_blank_lines(post_text).strip()

            if post_text.upper().startswith("SKIP"):
                reject(it, "AI returned SKIP")
                continue

            # 1) убираем недописанный хвост, если модель всё же оборвала текст
            post_text = trim_incomplete_tail(post_text)
            if not post_text:
                reject(it, "Post is unfinished and can't be repaired, skip")
                continue

            # 2) доводим до лимита длины без обрыва мысли
            post_text = await finalize_length(post_text)
            if not post_text:
                reject(it, "Can't fit post into length limit cleanly, skip")
                continue

            if len(post_text) < MIN_POST_LEN:
                reject(it, f"Post too short ({len(post_text)})")
                continue

            # 3) финальная страховка: публикуем только законченный текст
            if not is_complete_ending(post_text):
                reject(it, "Post doesn't end with a complete sentence, skip")
                continue

            if not has_strong_fact(post_text):
                reject(it, "No strong fact, skip")
                continue

            if looks_like_announcement(post_text):
                reject(it, "Looks like announcement, skip")
                continue

            if has_banned_title(post_text):
                reject(it, "Banned title, skip")
                continue

            if contains_banned_phrases(post_text):
                reject(it, "Contains banned phrase, skip")
                continue

            if is_banned_topic(post_text):
                reject(it, "Banned topic, skip")
                continue

            # 4) повтор темы: сверяем заголовок и текст с уже опубликованным
            headline = post_text.strip().split("\n", 1)[0].strip()
            if state.is_duplicate(headline, post_text) or state.is_repeated_theme(headline, post_text):
                duplicates_skipped += 1
                reject(it, f"Repeated theme, skip: {headline[:80]}")
                continue

            await send_to_telegram(session, post_text, it.url)
            await send_to_vk(session, post_text, it.url)

            state.mark_posted(it.uid, it.url, it.title, it.text,
                              extract_topic(f"{headline} {post_text}"),
                              headline=headline, post_text=post_text)
            posts_done += 1

        logger.info(f"📊 Done: {posts_done} posted, {rejected} rejected, {duplicates_skipped} duplicates")
        stats = state.get_recent_topics_stats()
        if stats:
            logger.info(f"📈 Recent topics: {stats}")

if __name__ == "__main__":
    asyncio.run(main())
