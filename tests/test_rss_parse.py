#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Проверка устойчивости разбора RSS (офлайн, без сети/Groq).

- NASA отдаёт ленту с "склеенными" атрибутами без пробела -> чинится разбором.
- HTML-страница (auth-controller.indicator.ru) -> пусто, без падения.
- Ссылка на корень сайта не попадает в кандидатов.
"""
import asyncio
import os
import sys

os.environ.setdefault("GROQ_API_KEY", "test")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("CHANNEL_ID", "test")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import facts_generator as fg  # noqa: E402


MALFORMED = (
    b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"\n'
    b'\txmlns:content="http://purl.org/rss/1.0/modules/content/"\n'
    b'\t xmlns:apod="https://science.nasa.gov/apod/"xmlns:media="http://search.yahoo.com/mrss/" >\n'
    b'<channel><title>NASA</title>'
    b'<link>https://science.nasa.gov</link>'
    b'<item><link>https://science.nasa.gov/image-article/apod-x/</link></item>'
    b'<item><link>https://science.nasa.gov/article/other/</link></item>'
    b'</channel></rss>'
)


def _run(data):
    async def fake_get(session, url, retries=2):
        return data

    old = fg.http_get_with_retry
    fg.http_get_with_retry = fake_get
    try:
        return asyncio.run(fg.fetch_rss_links(object(), "https://science.nasa.gov/feed/"))
    finally:
        fg.http_get_with_retry = old


def test_malformed_nasa_feed_is_repaired():
    links = _run(MALFORMED)
    assert "https://science.nasa.gov/image-article/apod-x/" in links
    assert "https://science.nasa.gov/article/other/" in links


def test_root_homepage_link_filtered():
    links = _run(MALFORMED)
    assert "https://science.nasa.gov" not in links


def test_html_page_returns_empty():
    html = b"<!DOCTYPE html><html><head><title>Auth-controller</title></head><body>x</body></html>"
    assert _run(html) == []
