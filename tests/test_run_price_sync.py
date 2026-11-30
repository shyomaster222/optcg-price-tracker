"""Regression tests for the ordered scrape-first RCJ price-sync job."""

import pytest

from scripts.run_price_sync import refresh_prices_or_raise


class _FakeManager:
    results = {}

    def run_all(self):
        return self.results


def test_refresh_prices_returns_fuji_row_count(monkeypatch):
    _FakeManager.results = {"FujiCardShop": [{"price": 100}, {"price": 200}]}
    monkeypatch.setattr(
        "app.scrapers.scraper_manager.ScraperManager", _FakeManager
    )

    assert refresh_prices_or_raise() == 2


def test_refresh_prices_refuses_stale_report(monkeypatch):
    _FakeManager.results = {"FujiCardShop": []}
    monkeypatch.setattr(
        "app.scrapers.scraper_manager.ScraperManager", _FakeManager
    )

    with pytest.raises(RuntimeError, match="refusing to sync or send a stale report"):
        refresh_prices_or_raise()


def test_failed_refresh_sends_loud_stale_email_instead_of_nothing(app, monkeypatch):
    """19 Sep - 30 Nov 2026: refresh failed, main() raised, NO email went out."""
    import sys
    import scripts.run_price_sync as rps

    _FakeManager.results = {"FujiCardShop": []}
    monkeypatch.setattr("app.scrapers.scraper_manager.ScraperManager", _FakeManager)
    monkeypatch.setattr(rps, "create_app", lambda start_scheduler=False: app)
    monkeypatch.setattr(rps, "run_price_sync",
                        lambda: pytest.fail("sync must be skipped when Fuji refresh fails"))
    sent = []
    monkeypatch.setattr("app.services.email_service.send_price_sync_report", sent.append)
    monkeypatch.setattr(sys, "argv", ["run_price_sync.py", "--refresh-prices", "--email"])

    with pytest.raises(SystemExit) as exc:
        rps.main()
    assert exc.value.code == 1
    assert len(sent) == 1
    assert sent[0]["sync_skipped"] is True
    assert sent[0]["fuji_stale"] is True


def test_stale_subject_and_banner_when_no_fuji_data_at_all(app, monkeypatch):
    from app.services import email_service

    app.config["RESEND_API_KEY"] = "k"
    app.config["COMPANY_EMAIL"] = "a@example.com"
    captured = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(json)
        return _Resp()

    monkeypatch.setattr(email_service.requests, "post", fake_post)
    summary = {"dry_run": False, "counts": {}, "results": [], "sync_skipped": True,
               "fuji_stale": True, "fuji_age_hours": None, "note": "Fuji refresh failed"}
    with app.app_context():
        email_service.send_price_sync_report(summary)
    assert captured["subject"].startswith("⚠️ Fuji prices stale – sync skipped")
    assert "no Fuji data at all" in captured["html"]


def test_fuji_freshness_with_no_rows_is_stale(app):
    from app.services.price_sync_service import fuji_freshness

    with app.app_context():
        f = fuji_freshness(48)
    assert f["fuji_stale"] is True
    assert f["fuji_age_hours"] is None
