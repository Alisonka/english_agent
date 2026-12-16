from __future__ import annotations

from typing import cast

import httpx
import pytest

from english_agent.research.sitemaps import SitemapIndex
from english_agent.research.tools import LiveResearchTools

ARTICLE = "https://skyeng.ru/articles/present-perfect/"
HTML = "<html><head><title>Present Perfect</title></head><body><article><p>Text.</p></article></body></html>"


def _tools(handler: httpx.MockTransport) -> LiveResearchTools:
    return LiveResearchTools(httpx.AsyncClient(transport=handler), cast(SitemapIndex, None), 1000)


async def test_a_redirect_off_the_allowlist_is_refused_before_it_is_requested() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.example/page"})

    with pytest.raises(ValueError, match="outside the allowed sites"):
        await _tools(httpx.MockTransport(handler)).fetch_page(ARTICLE)
    assert requested == [ARTICLE]


async def test_a_redirect_inside_the_allowlist_is_followed() -> None:
    target = "https://skyeng.ru/articles/present-perfect-tense/"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == ARTICLE:
            return httpx.Response(301, headers={"location": "/articles/present-perfect-tense/"})
        assert str(request.url) == target
        return httpx.Response(200, text=HTML)

    page = await _tools(httpx.MockTransport(handler)).fetch_page(ARTICLE)
    assert page.url == ARTICLE
