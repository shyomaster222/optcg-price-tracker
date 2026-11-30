"""Regression tests for the Fuji Store API scraper (outage 19 Sep - 30 Nov 2026)."""

from unittest.mock import MagicMock

import pytest

from app.scrapers.fujicardshop_scraper import FujiCardShopScraper
from app.scrapers.rarecardsjapan_scraper import SET_PATTERNS as RCJ_PATTERNS
import re


def _api_product(name, price_cents, in_stock=True, slug="x"):
    return {
        "name": name,
        "permalink": f"https://www.fujicardshop.com/product/{slug}/",
        "is_in_stock": in_stock,
        "prices": {"price": str(price_cents), "currency_code": "USD", "currency_minor_unit": 2},
    }


@pytest.mark.parametrize("name,expected", [
    ("EB-03 Heroines Edition Booster Box (Japanese)", "EB-03"),
    ("ONE PIECE Heroines Edition Sealed Case JAPANESE", "EB-03"),
    ("EB-05 Heroines Edition vol.2 Booster Box (Japanese)", "EB-05"),
    ("Heroines Edition Vol. 2 Sealed Case (Japanese)", "EB-05"),
    ("Heroines Edition Vol 2 Booster Box Japanese", "EB-05"),
])
def test_eb05_heroines_vol2_is_not_eb03(name, expected):
    assert FujiCardShopScraper()._detect_set_code(name) == expected


def test_rcj_scraper_eb03_pattern_skips_vol2():
    pat = RCJ_PATTERNS["EB-03"]
    assert re.search(pat, "EB-03 Heroines Edition (Japanese)", re.I)
    assert not re.search(pat, "Heroines Edition vol.2 (Japanese) Booster Box", re.I)


def test_eb03_and_eb05_parse_to_distinct_records():
    s = FujiCardShopScraper()
    eb03 = s._parse_api_product(_api_product("EB-03 Heroines Edition Booster Box Japanese", 9300))
    eb05 = s._parse_api_product(_api_product("EB-05 Heroines Edition vol.2 Booster Box Japanese", 7800))
    assert (eb03["set_code"], eb03["price_usd"]) == ("EB-03", 93.0)
    assert (eb05["set_code"], eb05["price_usd"]) == ("EB-05", 78.0)


def test_scrape_uses_page_size_cloudflare_allows_and_paginates(monkeypatch):
    s = FujiCardShopScraper()
    assert s.PER_PAGE <= 50  # per_page=100 gets a Cloudflare 403
    page1 = [_api_product(f"OP-{i:02d} Booster Box Japanese", 10000) for i in range(1, 16)]
    page1 += [_api_product("Weiss Schwarz Booster", 5000)] * (s.PER_PAGE - len(page1))
    page2 = [_api_product("OP-16 Booster Box Japanese", 6800)]
    urls = []

    def fake_fetch(url, **kw):
        urls.append(url)
        resp = MagicMock()
        resp.json.return_value = page1 if "page=1&" in url else page2
        return resp

    monkeypatch.setattr(s, "fetch", fake_fetch)
    recs = s.scrape()
    assert len(urls) == 2
    assert all(f"per_page={s.PER_PAGE}&" in u for u in urls)
    assert len(recs) == 16


def test_scrape_raises_when_first_page_blocked(monkeypatch):
    """A blocked first page must be a FAILURE, not a silent empty success."""
    s = FujiCardShopScraper()

    def blocked(url, **kw):
        raise Exception("403 Client Error: Forbidden")

    monkeypatch.setattr(s, "fetch", blocked)
    with pytest.raises(RuntimeError, match="unreachable"):
        s.scrape()
    assert s.run() == []
    assert s.status.total_failures == 1
