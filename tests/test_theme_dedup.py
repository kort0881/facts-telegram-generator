#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка антиповтора тем на реальной ленте канала (офлайн, без сети/Groq).

Запуск: pytest -q tests/test_theme_dedup.py
        или python tests/test_theme_dedup.py
"""
import os
import sys
import tempfile

os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("CHANNEL_ID", "test")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import facts_generator as fg  # noqa: E402

# Реальные посты канала «Что ты не знал» (номер сообщения → заголовок), сверху старые
FEED = [
    ("1074", "В 1904 году шведский математик Хельге фон Кох опубликовал кривую, получаемую из трёх копий своей «кривой Коха»."),
    ("1082", "Гигантская альдабра Джонатан, родившийся в 1832 году, отмечает почти 194 года жизни."),
    ("1096", "🧠 Алцгеймер подводит к переменам ещё до памяти 🚦"),
    ("1106", "🦘 Древний «транспорт» на острова: 42 000 лет назад 🌊"),
    ("1108", "🕰️ Чай пришёл в Британию в 1650‑х годах, а уже к 1700‑м стал «лекарством от всех болезней» 🌿"),
    ("1116", "⚡️ Фрактал Серпинского: от 1915 года до вашего экрана 🧩"),
    ("1120", "🦘 Далёкое «перевозка» 42 тыс. лет назад 🌏"),
    ("1121", "🌀 Фракталы Ньютона: как квадратный корень стал картинкой 🎨"),
    ("1124", "🗺️ Меркатор и его вечный «глобус» 🌍"),
    ("1125", "🚀 Графен — «электрический» щит в солнечной энергии ⚡"),
    ("1133", "Учёные‑математики впервые описали «драконий» фрактал в 1970‑х годах, а в 1982‑м Хаузер доказал свойство."),
    ("1137", "Множество Мандельброта, открытое Бенуа Мандельбротом в 1980‑х, состоит из точек c на комплексной плоскости."),
    ("1146", "🌀 Фракталы, которые «живут» на границе хаоса, и их тайна 🧩"),
]


def _state_with_first_posts():
    tmp = tempfile.mkdtemp()
    st = fg.FactsState(os.path.join(tmp, "facts_state.json"))
    for mid, headline in FEED[:6]:
        st.mark_posted(f"fact_{mid}", f"https://example.com/{mid}",
                       f"https://example.com/{mid}", headline, "other",
                       headline=headline, post_text=headline)
    return st


def test_fractal_repeat_is_blocked():
    st = _state_with_first_posts()
    assert st.is_repeated_theme(
        "🌀 Фракталы Ньютона: как квадратный корень стал картинкой 🎨",
        "Фракталы Ньютона — фрактал, полученный методом Ньютона.",
    ), "фрактал Ньютона после Коха/Серпинского должен отсекаться"
    assert st.is_repeated_theme(
        "Драконий фрактал: кривая дракона",
        "Учёные описали фрактал дракона, самоподобная кривая.",
    ), "драконий фрактал должен отсекаться"


def test_near_duplicate_story_is_blocked():
    st = _state_with_first_posts()
    assert st.is_repeated_theme(FEED[6][1], FEED[6][1]), \
        "повтор сюжета «42 000 лет перевозка» должен отсекаться"


def test_new_themes_pass():
    st = _state_with_first_posts()
    assert not st.is_repeated_theme(
        "🦅 Кошмар для мартышек: ястребы вешали их с утёса 🦍",
        "В 1930-х годах наблюдатели описали охоту ястреба на мартышек.",
    ), "новая тема (ястребы и мартышки) не должна блокироваться"
    assert not st.is_repeated_theme(
        "🚀 Рекорд LHC: 13,6 ТэВ за один удар 🚀",
        "В 2023 году коллайдер LHC разогнал протоны до 13,6 ТэВ.",
    ), "новая тема (LHC) не должна блокироваться"


def test_common_words_do_not_block_new_theme():
    st = _state_with_first_posts()
    # реальный случай прогона 26.12: слова «возник», «нибуд», «част» есть в старых постах,
    # но сюжет другой — пост должен пройти
    assert not st.is_repeated_theme(
        "🌊 Тихоокеанский крик в Средиземье 🌊",
        "Учёные выяснили, что это может возникнуть, если что-нибудь произойдёт в частях океана.",
    ), "общие слова не повод пропускать пост"


def test_extract_topic():
    assert fg.extract_topic(FEED[0][1]) == "math"
    assert fg.extract_topic("Фракталы Ньютона") == "math"
    assert fg.extract_topic("🍼🐘 Слёзы и трубные приветствия: как слонёнок нашёл семью") == "nature"


def test_junk_article_filter():
    assert fg.looks_like_junk_article(
        "Every print subscription comes with full digital access. "
        "This is a human-written story voiced by AI.")
    assert fg.looks_like_junk_article(
        "Вы сможете увидеть эту публикацию в личном кабинете. "
        "Для просмотра анимации необходимо включить JavaScript.")
    assert not fg.looks_like_junk_article(
        "В 1979 году Бенуа Мандельброт описал множество, итерации которого ограничены.")
