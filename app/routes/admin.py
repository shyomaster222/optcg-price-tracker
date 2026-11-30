"""
app/routes/admin.py

Admin / internal routes, including the scraper-health dashboard.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, current_app

from app.models.price import PriceHistory
from app.models.retailer import Retailer
from app.scrapers.scraper_manager import ScraperManager

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def _admin_key() -> str:
    return current_app.config.get("SHOPIFY_ADMIN_TOKEN") or os.environ.get("SHOPIFY_ADMIN_TOKEN") or ""


@admin_bp.before_request
def _gate_admin_writes():
    """Require a key for any state-changing (POST) admin request. Reads stay open.

    Key via `X-Admin-Key` / `X-Ingest-Key` header or `?key=`, matching
    SHOPIFY_ADMIN_TOKEN. If no token is configured (local/dev), the gate is off."""
    if request.method != "POST":
        return None
    expected = _admin_key()
    if not expected:
        # Fail closed: no key configured -> deny writes rather than open them up.
        return jsonify({"error": "admin writes locked: SHOPIFY_ADMIN_TOKEN not configured"}), 503
    provided = (request.headers.get("X-Admin-Key")
                or request.headers.get("X-Ingest-Key")
                or request.args.get("key"))
    if provided != expected:
        return jsonify({"error": "unauthorized — missing/invalid admin key"}), 401
    return None


@admin_bp.route("/health")
def health_dashboard():
    manager = ScraperManager()
    statuses = manager.get_all_statuses()

    since = datetime.utcnow() - timedelta(hours=24)
    for name, status in statuses.items():
        retailer = Retailer.query.filter_by(name=name).first()
        if retailer:
            status["prices_last_24h"] = (
                PriceHistory.query
                .filter(
                    PriceHistory.retailer_id == retailer.id,
                    PriceHistory.scraped_at >= since,
                )
                .count()
            )
        else:
            status["prices_last_24h"] = 0

    return render_template("admin/health.html", statuses=statuses)


@admin_bp.route("/health/json")
def health_json():
    manager = ScraperManager()
    statuses = manager.get_all_statuses()

    since = datetime.utcnow() - timedelta(hours=24)
    for name, status in statuses.items():
        retailer = _retailer_for_status(manager, name)
        if retailer:
            status["prices_last_24h"] = (
                PriceHistory.query
                .filter(
                    PriceHistory.retailer_id == retailer.id,
                    PriceHistory.scraped_at >= since,
                )
                .count()
            )
            newest = (PriceHistory.query.filter_by(retailer_id=retailer.id)
                      .order_by(PriceHistory.scraped_at.desc()).first())
            status["newest_price_at"] = newest.scraped_at.isoformat() if newest else None
        else:
            status["prices_last_24h"] = 0

        for key in ("last_run", "last_success", "last_failure"):
            val = status.get(key)
            if isinstance(val, datetime):
                status[key] = val.isoformat()

    # NOTE: total_runs etc. above come from a fresh ScraperManager, so they are
    # always 0. Use prices_last_24h / newest_price_at and the scheduler block.
    from flask import current_app
    sched = current_app.extensions.get("apscheduler")
    statuses["_scheduler"] = {
        "running": bool(sched and sched.running),
        "jobs": [{"id": j.id, "next_run": j.next_run_time.isoformat() if j.next_run_time else None}
                 for j in (sched.get_jobs() if sched else [])],
    }
    return jsonify(statuses)


def _retailer_for_status(manager, name):
    """Find the DB retailer for a scraper by slug (DB names differ, e.g.
    'Rare Cards Japan' vs scraper name 'RareCardsJapan')."""
    scraper = manager.get_scraper(name)
    slug = getattr(scraper, "retailer_slug", None)
    if slug:
        r = Retailer.query.filter_by(slug=slug).first()
        if r:
            return r
    return Retailer.query.filter_by(name=name).first()


@admin_bp.route("/ping")
def ping():
    return jsonify({"status": "ok", "timestamp": datetime.utcnow().isoformat()})


@admin_bp.route("/preview-email")
def preview_email():
    from app.services.email_service import _build_report, _build_html
    from flask import Response
    report = _build_report()
    html = _build_html(report)
    return Response(html, mimetype="text/html")


@admin_bp.route("/send-report", methods=["POST"])
def trigger_report():
    import requests as http_requests
    from app.services.email_service import _build_report
    api_key = __import__('flask').current_app.config.get("RESEND_API_KEY")
    company_email = __import__('flask').current_app.config.get("COMPANY_EMAIL")
    report = _build_report()
    from app.services.email_service import _build_html
    html_body = _build_html(report)
    flagged = report["flagged"]
    date_str = report["date"]
    subject = f"[OPTCG Price Report] {date_str} — {flagged} product{'s' if flagged != 1 else ''} flagged"
    resp = http_requests.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"from": f"OPTCG Tracker <{company_email}>", "to": [company_email], "subject": subject, "html": html_body},
        timeout=15,
    )
    return jsonify({
        "status": "ok",
        "report_rows": report["total"],
        "flagged": flagged,
        "fuji_rows": len(report.get("fuji_rows", [])),
        "fuji_flagged": report.get("fuji_flagged", 0),
        "to": company_email,
        "subject": subject,
        "resend_status": resp.status_code,
        "resend_body": resp.json(),
    })


@admin_bp.route("/run-scraper", methods=["POST"])
def trigger_scraper():
    """Kick off a full scrape in a background thread and return immediately.

    Running run_all() inline would block the single web worker (and hit Railway's
    ~60s edge timeout), so it runs detached; poll /admin/fuji-urls for freshness."""
    from threading import Thread
    from flask import current_app

    app_obj = current_app._get_current_object()

    def _bg():
        with app_obj.app_context():
            try:
                from app.scrapers.scraper_manager import ScraperManager
                ScraperManager().run_all()
            except Exception:
                app_obj.logger.exception("manual scrape failed")

    Thread(target=_bg, daemon=True).start()
    return jsonify({"status": "started",
                    "note": "scrape running in background; check /admin/fuji-urls in ~1-2 min"})


@admin_bp.route("/run-price-sync", methods=["POST"])
def run_price_sync_route():
    from flask import request
    from app.extensions import db as _db
    _db.create_all()  # ensure price_sync_log exists
    from app.services.price_sync_service import run_price_sync
    summary = run_price_sync()
    if request.args.get("email") == "1":
        from app.services.email_service import send_price_sync_report
        send_price_sync_report(summary)
    return jsonify({
        "enabled": summary["enabled"],
        "dry_run": summary["dry_run"],
        "counts": summary["counts"],
        "note": summary.get("note"),
        "results": summary["results"],
    })


@admin_bp.route("/apply-price/<int:variant_id>", methods=["POST"])
def apply_price_route(variant_id):
    from app.services.price_sync_service import apply_one
    result = apply_one(variant_id)
    return jsonify(result), (200 if result.get("ok") else 400)


@admin_bp.route("/price-review")
def price_review():
    """Show the most recent HELD items with an Apply button each."""
    from flask import Response
    from app.models.price_sync_log import PriceSyncLog
    from sqlalchemy import func

    # Latest log row per variant, then keep those whose latest action is 'held'.
    subq = (
        PriceHistory.query.session.query(
            PriceSyncLog.rcj_variant_id.label("vid"),
            func.max(PriceSyncLog.created_at).label("latest"),
        )
        .group_by(PriceSyncLog.rcj_variant_id)
        .subquery()
    )
    latest_rows = (
        PriceSyncLog.query
        .join(subq, (PriceSyncLog.rcj_variant_id == subq.c.vid)
              & (PriceSyncLog.created_at == subq.c.latest))
        .order_by(PriceSyncLog.set_code, PriceSyncLog.product_type)
        .all()
    )
    held = [r for r in latest_rows if r.action == "held"]

    # Live inventory for the held variants (Admin API) so stock shows on the page.
    stock = {}
    try:
        from app.services import rcj_shopify
        stock = rcj_shopify.fetch_prices_by_variant_ids([r.rcj_variant_id for r in held])
    except Exception:
        stock = {}

    def fmt(v):
        return f"${float(v):.0f}" if v is not None else "—"

    def stock_cell(vid):
        inv = (stock.get(int(vid)) or {}).get("inventory")
        if inv is None:
            return '<span style="color:#888;">—</span>'
        if inv <= 0:
            return '<span style="color:#c0392b;font-weight:bold;">Out</span>'
        return str(inv)

    rows_html = ""
    for r in held:
        pct = f"{r.pct_change * 100:+.1f}%" if r.pct_change is not None else "—"
        rows_html += f"""
        <tr id="row-{r.rcj_variant_id}">
          <td>{r.set_code} {r.product_type}</td>
          <td style="text-align:center;">{stock_cell(r.rcj_variant_id)}</td>
          <td style="text-align:right;">{fmt(r.current_price)}</td>
          <td style="text-align:right;">{fmt(r.fuji_price)}</td>
          <td style="text-align:right;"><b>{fmt(r.target_price)}</b></td>
          <td style="text-align:right;">{pct}</td>
          <td><button onclick="applyOne({r.rcj_variant_id})">Apply</button></td>
        </tr>"""
    if not rows_html:
        rows_html = '<tr><td colspan="7" style="text-align:center;color:#666;padding:16px;">Nothing held for review 🎉</td></tr>'

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>RCJ Price Review</title>
    <style>
      body{{font-family:Arial,sans-serif;max-width:960px;margin:auto;padding:24px;color:#222;}}
      table{{border-collapse:collapse;width:100%;font-size:14px;}}
      th,td{{border:1px solid #ddd;padding:8px;}}
      th{{background:#c0392b;color:#fff;}}
      button{{cursor:pointer;padding:6px 12px;}}
      #applyAll{{margin:12px 0;padding:8px 16px;background:#1a5276;color:#fff;border:none;border-radius:4px;}}
      #msg{{margin:12px 0;font-weight:bold;}}
    </style></head><body>
    <h2>RCJ Price Review — held changes</h2>
    <p>These moved more than your tolerance or fall below your floor. <b>Clicking Apply changes that product's price on your store right away</b> (a manual apply is always live, even while the daily automation is in dry-run). "Out" means you have no stock — usually skip those.</p>
    <button id="applyAll" onclick="applyAll()">Apply all held</button>
    <div id="msg"></div>
    <table>
      <thead><tr><th style="text-align:left;">Product</th><th>Stock</th><th>Current</th><th>Fuji</th><th>New price</th><th>Change</th><th>Action</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
    <script>
      // Admin key is entered once and kept in this browser only (never in the URL
      // or email). It is sent solely as a request header.
      function ensureKey() {{
        let k = localStorage.getItem('rcj_admin_key') || '';
        if (!k) {{
          k = (window.prompt('Enter your admin key to apply changes:') || '').trim();
          if (k) localStorage.setItem('rcj_admin_key', k);
        }}
        return k;
      }}
      async function applyOne(vid) {{
        const msg = document.getElementById('msg');
        const key = ensureKey();
        if (!key) {{ msg.textContent = 'Admin key required to apply.'; return; }}
        msg.textContent = 'Applying ' + vid + ' ...';
        const resp = await fetch('/admin/apply-price/' + vid, {{method:'POST', headers:{{'X-Admin-Key': key}}}});
        if (resp.status === 401) {{ localStorage.removeItem('rcj_admin_key'); msg.textContent = '❌ Wrong admin key — cleared, try again.'; return; }}
        const data = await resp.json();
        if (data.ok) {{
          const row = document.getElementById('row-' + vid);
          if (row) row.style.opacity = 0.4;
          msg.textContent = '✅ Updated on store: $' + data.current + ' -> $' + data.target;
        }} else {{
          msg.textContent = '❌ ' + vid + ': ' + data.error;
        }}
      }}
      async function applyAll() {{
        const ids = [...document.querySelectorAll('tr[id^=row-]')].map(r => r.id.replace('row-',''));
        for (const vid of ids) {{ await applyOne(vid); }}
      }}
    </script>
    </body></html>"""
    return Response(html, mimetype="text/html")


@admin_bp.route("/debug-email", methods=["POST"])
def debug_email():
    """Diagnose the price-sync email: config, last scheduler run, live send status."""
    import requests as R
    from app.models.price_sync_log import PriceSyncLog
    from app.services.price_sync_service import run_price_sync
    from app.services.email_service import _build_price_sync_html

    cfg = current_app.config
    out = {
        "resend_key_set": bool(cfg.get("RESEND_API_KEY")),
        "company_email": cfg.get("COMPANY_EMAIL"),
        "price_sync_enabled": cfg.get("PRICE_SYNC_ENABLED"),
    }
    last = PriceSyncLog.query.order_by(PriceSyncLog.created_at.desc()).first()
    out["last_sync_log_at"] = last.created_at.isoformat() if last and last.created_at else None

    if not (cfg.get("RESEND_API_KEY") and cfg.get("COMPANY_EMAIL")):
        out["error"] = "RESEND_API_KEY or COMPANY_EMAIL not configured"
        return jsonify(out)

    summary = run_price_sync()
    html = _build_price_sync_html(summary)
    try:
        resp = R.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {cfg['RESEND_API_KEY']}", "Content-Type": "application/json"},
            json={"from": f"RCJ Price Sync <{cfg['COMPANY_EMAIL']}>", "to": [cfg["COMPANY_EMAIL"]],
                  "subject": "[RCJ Price Sync] test send", "html": html},
            timeout=15,
        )
        out["resend_status"] = resp.status_code
        out["resend_body"] = resp.json()
    except Exception as e:
        out["send_exception"] = f"{type(e).__name__}: {e}"
    return jsonify(out)


@admin_bp.route("/debug-rcj-admin")
def debug_rcj_admin():
    """Diagnose why the RCJ Admin-API scraper returns nothing on Railway."""
    from app.scrapers.rarecardsjapan_scraper import RareCardsJapanScraper
    from app.services import rcj_shopify
    import os
    out = {"has_token_env": bool(os.environ.get("SHOPIFY_ADMIN_TOKEN")),
           "shop_env": os.environ.get("SHOPIFY_SHOP")}
    try:
        prods = rcj_shopify.fetch_products_admin()
        out["products_admin_count"] = len(prods)
        out["sample"] = prods[:2]
    except Exception as e:
        out["fetch_error"] = f"{type(e).__name__}: {str(e)[:300]}"
    try:
        recs = RareCardsJapanScraper().scrape()
        out["scrape_count"] = len(recs)
    except Exception as e:
        out["scrape_error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return jsonify(out)


@admin_bp.route("/debug-fuji-api")
def debug_fuji_api():
    """Test from Railway whether Fuji's JSON Store API is reachable (vs the CF-blocked
    web page). If this returns 200, we can scrape Fuji from Railway again (no Mac)."""
    from app.scrapers.fujicardshop_scraper import FujiCardShopScraper
    s = FujiCardShopScraper()
    out = {}
    targets = {
        "store_api": "https://www.fujicardshop.com/wp-json/wc/store/v1/products?per_page=3",
        "category_page": "https://www.fujicardshop.com/product-category/one-piece/?currency=USD",
        # The exact URL the daily scrape uses (page 1).
        "scrape_url": (f"{s.API_URL}?per_page={s.PER_PAGE}&page=1"
                       "&category=one-piece&currency=USD"),
    }
    for name, url in targets.items():
        try:
            r = s.fetch(url)
            out[name] = {"status": r.status_code, "len": len(r.text), "sample": r.text[:120]}
        except Exception as e:
            out[name] = {"error": str(e)[:120]}
    return jsonify(out)


@admin_bp.route("/ingest-fuji", methods=["POST"])
def ingest_fuji():
    """Ingest Fuji price rows scraped elsewhere (Railway's IP is Cloudflare-blocked).

    Auth: X-Ingest-Key header must equal SHOPIFY_ADMIN_TOKEN. Body:
    {"fuji": [{set_code, product_type, price_usd, in_stock, source_url, set_name?}]}"""
    from flask import request, current_app
    from app.extensions import db as _db
    from app.models.product import Product
    from datetime import datetime

    expected = current_app.config.get("SHOPIFY_ADMIN_TOKEN")
    if not expected or request.headers.get("X-Ingest-Key") != expected:
        return jsonify({"error": "unauthorized"}), 401

    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    if fuji is None:
        return jsonify({"error": "fujicardshop retailer not found"}), 404

    recs = (request.get_json(force=True, silent=True) or {}).get("fuji", [])
    now = datetime.utcnow()
    n = 0
    for f in recs:
        sc, pt = f.get("set_code"), f.get("product_type")
        price = f.get("price_usd")
        if not sc or not pt or price is None:
            continue
        prod = Product.query.filter_by(set_code=sc, product_type=pt).first()
        if prod is None:
            prod = Product(set_code=sc, set_name=f.get("set_name") or sc, product_type=pt)
            _db.session.add(prod)
            _db.session.flush()
        _db.session.add(PriceHistory(
            product_id=prod.id, retailer_id=fuji.id, price=price, price_usd=price,
            currency="USD", in_stock=bool(f.get("in_stock", True)),
            source_url=f.get("source_url"), scraped_at=now))
        n += 1
    _db.session.commit()
    return jsonify({"ingested": n, "scraped_at": now.isoformat()})


@admin_bp.route("/fuji-urls")
def fuji_urls_route():
    """Fast DB-only dump of the latest Fuji price + source_url per product.

    Lightweight (single query, no storefront fetch) so it won't block the web
    worker. The RCJ side of the price map is joined client-side."""
    from app.models.product import Product
    from app.models.price import PriceHistory
    from sqlalchemy import func

    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    if fuji is None:
        return jsonify({"error": "fujicardshop retailer not found"}), 404

    # Latest Fuji price row per product (one grouped query + join).
    subq = (
        PriceHistory.query.session.query(
            PriceHistory.product_id.label("pid"),
            func.max(PriceHistory.scraped_at).label("latest"),
        )
        .filter(PriceHistory.retailer_id == fuji.id)
        .group_by(PriceHistory.product_id)
        .subquery()
    )
    rows = (
        PriceHistory.query
        .join(subq, (PriceHistory.product_id == subq.c.pid)
              & (PriceHistory.scraped_at == subq.c.latest))
        .filter(PriceHistory.retailer_id == fuji.id)
        .all()
    )
    out = []
    for r in rows:
        prod = Product.query.get(r.product_id)
        if not prod or not r.source_url:
            continue
        out.append({
            "set_code": prod.set_code,
            "product_type": prod.product_type,
            "source_url": r.source_url,
            "price_usd": float(r.price_usd) if r.price_usd is not None else (float(r.price) if r.price else None),
            "in_stock": bool(r.in_stock),
            "scraped_at": r.scraped_at.isoformat() if r.scraped_at else None,
        })
    return jsonify({"count": len(out), "fuji": out})


@admin_bp.route("/build-price-map", methods=["POST"])
def build_price_map_route():
    """Generate the draft price map on the server (where Fuji DB + RCJ live).

    Returns the draft JSON for you to review, save as price_map.json, and commit."""
    from collections import defaultdict
    from app.scrapers.rarecardsjapan_scraper import RareCardsJapanScraper
    from scripts.build_price_map import fuji_from_db, build

    fuji_by_key = fuji_from_db()
    scraper = RareCardsJapanScraper()
    products = scraper._fetch_all_products()
    rcj_rows = []
    for p in products:
        set_code = scraper._detect_set_code(p.get("title", ""))
        if not set_code:
            continue
        ptype = scraper._detect_product_type(p.get("title", ""))
        variants = p.get("variants", []) or []
        for v in variants:
            try:
                price = float(v.get("price", "0"))
            except (ValueError, TypeError):
                price = None
            rcj_rows.append({
                "set_code": set_code, "product_type": ptype,
                "rcj_handle": p.get("handle", ""), "rcj_product_id": p.get("id"),
                "rcj_variant_id": v.get("id"), "rcj_variant_title": v.get("title"),
                "rcj_title": p.get("title", ""), "rcj_current_price": price,
                "rcj_variant_count": len(variants), "rcj_available": bool(v.get("available")),
            })
    mapped, review = build(fuji_by_key, rcj_rows)
    return jsonify({"price_map": mapped, "report": review,
                    "counts": {"mapped": len(mapped),
                               "enabled": sum(1 for m in mapped if m["enabled"])}})


@admin_bp.route("/debug-fuji")
def debug_fuji():
    from app.scrapers.fujicardshop_scraper import FujiCardShopScraper
    from bs4 import BeautifulSoup
    scraper = FujiCardShopScraper()
    url = "https://www.fujicardshop.com/product-category/one-piece/?currency=USD"
    try:
        resp = scraper.fetch(url)
        soup = BeautifulSoup(resp.text, "lxml")
        items = soup.select(".product, .type-product, li.product")
        titles = []
        for item in items[:5]:
            t = item.select_one(".woocommerce-loop-product__title, .product_title, h2, h3")
            p = item.select_one(".price .woocommerce-Price-amount bdi") or item.select_one(".woocommerce-Price-amount")
            titles.append({
                "title": t.get_text(strip=True) if t else None,
                "price_text": p.get_text(strip=True) if p else None,
            })
        return jsonify({
            "status_code": resp.status_code,
            "content_type": resp.headers.get("Content-Type"),
            "content_encoding": resp.headers.get("Content-Encoding"),
            "request_accept_encoding": scraper._get_headers().get("Accept-Encoding"),
            "html_length": len(resp.text),
            "product_elements_found": len(items),
            "first_5": titles,
            "raw_snippet": resp.text[:500],
        })
    except Exception as exc:
        return jsonify({"error": str(exc), "type": type(exc).__name__})


@admin_bp.route("/debug-rcj")
def debug_rcj():
    from app.scrapers.rarecardsjapan_scraper import RareCardsJapanScraper
    scraper = RareCardsJapanScraper()
    url = "https://www.rarecardsjapan.com/collections/booster-boxes/products.json?limit=250"
    try:
        resp = scraper.fetch(url)
        raw = resp.text[:300]
        try:
            data = resp.json()
            products = data.get("products", [])
            return jsonify({
                "url": url,
                "status_code": resp.status_code,
                "product_count": len(products),
                "titles": [p.get("title") for p in products[:5]],
            })
        except Exception as json_exc:
            return jsonify({
                "url": url,
                "status_code": resp.status_code,
                "json_error": str(json_exc),
                "raw_response": raw,
            })
    except Exception as exc:
        return jsonify({"url": url, "error": str(exc), "type": type(exc).__name__})


@admin_bp.route("/seed-missing-products", methods=["POST"])
def seed_missing_products():
    from app.models.product import Product
    from app.extensions import db as _db
    from datetime import date
    missing = [
        {"set_code": "OP-13", "set_name": "CARRYING ON HIS WILL", "set_name_jp": "受け継ぐ意志", "release_date": date(2025, 11, 7), "msrp_jpy": 6600},
        {"set_code": "OP-14", "set_name": "THE AZURE SEA'S SEVEN", "set_name_jp": "七海の覇王", "release_date": date(2026, 2, 6), "msrp_jpy": 6600},
        {"set_code": "OP-15", "set_name": "ADVENTURE ON KAMI'S ISLAND", "set_name_jp": "神の島の冒険", "release_date": date(2026, 5, 30), "msrp_jpy": 6600},
        {"set_code": "OP-16", "set_name": "THE HOUR OF DECISIVE BATTLE", "set_name_jp": "決戦の刻", "release_date": date(2026, 8, 29), "msrp_jpy": 6600},
        {"set_code": "EB-04", "set_name": "EGGHEAD CRISIS", "set_name_jp": "エッグヘッド危機", "release_date": date(2025, 9, 27), "msrp_jpy": 6600},
        {"set_code": "PRB-01", "set_name": "THE BEST", "set_name_jp": "THE BEST", "release_date": date(2024, 5, 25), "msrp_jpy": 8800},
        {"set_code": "PRB-02", "set_name": "THE BEST VOL.2", "set_name_jp": "THE BEST vol.2", "release_date": date(2025, 7, 19), "msrp_jpy": 8800},
    ]
    added = []
    for s in missing:
        for product_type in ("box", "case"):
            if not Product.query.filter_by(set_code=s["set_code"], product_type=product_type).first():
                _db.session.add(Product(**s, product_type=product_type))
                added.append(f"{s['set_code']} {product_type}")
    _db.session.commit()
    return jsonify({"added": added, "total_products": Product.query.count()})


@admin_bp.route("/seed-fuji", methods=["POST"])
def seed_fuji():
    existing = Retailer.query.filter_by(slug="fujicardshop").first()
    if existing:
        return jsonify({"status": "already_exists", "id": existing.id})
    from app.extensions import db as _db
    retailer = Retailer(
        name="FujiCardShop",
        slug="fujicardshop",
        base_url="https://www.fujicardshop.com",
        country="US",
        currency="USD",
        min_delay_seconds=2,
        max_delay_seconds=4,
        requests_per_minute=10,
        is_active=True,
    )
    _db.session.add(retailer)
    _db.session.commit()
    return jsonify({"status": "created", "id": retailer.id, "name": retailer.name})


@admin_bp.route("/seed-rcj", methods=["POST"])
def seed_rcj():
    existing = Retailer.query.filter_by(slug="rarecardsjapan").first()
    if existing:
        return jsonify({"status": "already_exists", "id": existing.id})
    from app.extensions import db as _db
    retailer = Retailer(
        name="Rare Cards Japan",
        slug="rarecardsjapan",
        base_url="https://www.rarecardsjapan.com",
        country="GB",
        currency="USD",
        min_delay_seconds=2,
        max_delay_seconds=4,
        requests_per_minute=10,
        is_active=True,
    )
    _db.session.add(retailer)
    _db.session.commit()
    return jsonify({"status": "created", "id": retailer.id, "name": retailer.name})


@admin_bp.route("/debug-fuji-rows")
def debug_fuji_rows():
    from app.models.product import Product
    from app.services.email_service import _build_fuji_rows, _latest_retailer_price
    rcj = Retailer.query.filter_by(slug="rarecardsjapan").first()
    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    if not rcj or not fuji:
        return jsonify({"error": "retailer not found"})
    # Check each product manually
    products = Product.query.order_by(Product.set_code, Product.product_type).all()
    result = []
    for p in products:
        rcj_entry = _latest_retailer_price(p.id, rcj.id)
        fuji_entry = _latest_retailer_price(p.id, fuji.id)
        result.append({
            "set_code": p.set_code,
            "product_type": p.product_type,
            "rcj_price": float(rcj_entry.price) if rcj_entry else None,
            "rcj_price_usd": float(rcj_entry.price_usd) if rcj_entry and rcj_entry.price_usd else None,
            "fuji_price": float(fuji_entry.price) if fuji_entry else None,
            "fuji_price_usd": float(fuji_entry.price_usd) if fuji_entry and fuji_entry.price_usd else None,
        })
    return jsonify({
        "fuji_rows_count": len(_build_fuji_rows(rcj.id)),
        "products": result
    })


@admin_bp.route("/debug-fuji-coverage")
def debug_fuji_coverage():
    from app.models.product import Product
    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    rcj = Retailer.query.filter_by(slug="rarecardsjapan").first()
    if not fuji or not rcj:
        return jsonify({"error": "retailer not found"})
    fuji_product_ids = {
        r[0] for r in
        PriceHistory.query.filter_by(retailer_id=fuji.id)
        .with_entities(PriceHistory.product_id).distinct().all()
    }
    rcj_product_ids = {
        r[0] for r in
        PriceHistory.query.filter_by(retailer_id=rcj.id)
        .with_entities(PriceHistory.product_id).distinct().all()
    }
    products = Product.query.order_by(Product.set_code, Product.product_type).all()
    coverage = [
        {
            "set_code": p.set_code,
            "product_type": p.product_type,
            "has_fuji": p.id in fuji_product_ids,
            "has_rcj": p.id in rcj_product_ids,
        }
        for p in products
    ]
    missing_fuji = [c for c in coverage if not c["has_fuji"]]
    return jsonify({
        "total_products": len(products),
        "with_fuji_price": len(fuji_product_ids),
        "with_rcj_price": len(rcj_product_ids),
        "in_both": len(fuji_product_ids & rcj_product_ids),
        "missing_fuji": missing_fuji,
    })


@admin_bp.route("/debug-op05")
def debug_op05():
    from app.models.product import Product
    product = Product.query.filter_by(set_code="OP-05", product_type="box").first()
    if not product:
        return jsonify({"error": "OP-05 box not found"})
    rows = (
        PriceHistory.query
        .filter_by(product_id=product.id)
        .order_by(PriceHistory.scraped_at.desc())
        .all()
    )
    rcj = Retailer.query.filter_by(slug="rarecardsjapan").first()
    return jsonify({
        "product_id": product.id,
        "total_price_rows": len(rows),
        "prices": [
            {
                "retailer_id": r.retailer_id,
                "retailer": Retailer.query.get(r.retailer_id).name if Retailer.query.get(r.retailer_id) else "?",
                "price": float(r.price) if r.price else None,
                "price_usd": float(r.price_usd) if r.price_usd else None,
                "currency": r.currency,
                "scraped_at": r.scraped_at.isoformat(),
            }
            for r in rows
        ],
        "rcj_retailer_id": rcj.id if rcj else None,
    })


@admin_bp.route("/debug-db")
def debug_db():
    from app.models.product import Product
    from sqlalchemy import distinct
    retailers = Retailer.query.all()
    retailer_info = [{"id": r.id, "name": r.name, "slug": r.slug} for r in retailers]
    rcj = Retailer.query.filter_by(slug="rarecardsjapan").first()
    rcj_price_count = (
        PriceHistory.query.filter_by(retailer_id=rcj.id).count() if rcj else 0
    )
    all_products = Product.query.order_by(Product.set_code, Product.product_type).all()
    # Which products have RCJ prices?
    rcj_product_ids = set()
    if rcj:
        rows = PriceHistory.query.filter_by(retailer_id=rcj.id).with_entities(PriceHistory.product_id).distinct().all()
        rcj_product_ids = {r[0] for r in rows}
    product_coverage = [
        {
            "set_code": p.set_code,
            "product_type": p.product_type,
            "has_rcj_price": p.id in rcj_product_ids,
        }
        for p in all_products
    ]
    missing = [p for p in product_coverage if not p["has_rcj_price"]]
    return jsonify({
        "retailers": len(retailer_info),
        "total_products": len(all_products),
        "rcj_price_rows": rcj_price_count,
        "products_with_rcj_price": len(rcj_product_ids),
        "missing_rcj_price": missing,
    })
