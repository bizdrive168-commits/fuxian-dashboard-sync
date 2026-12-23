#!/usr/bin/env python3
"""
shopee-dashboard-sync.py  v3
ดึงข้อมูล Shopee Seller Center ผ่าน Playwright แล้วส่งไป dashboard จาก 2 แหล่ง:

1. Business Insights (/datacenter/overview → mydata/v3/dashboard/key-metrics)
   = ยอดขาย "ทั้งร้าน" จริง (confirmed_gmv — แท็บ "ยืนยันแล้ว" ช่อง "ยอดขาย") + ผู้เข้าชมร้าน/คนกดดูสินค้า
2. หน้าโฆษณา (marketing/pas → get_time_graph) = ค่าแอดรายวัน + ยอดที่มาจากแอด

merge ต่อวัน: gmv/orders จาก Business Insights, adSpend จากหน้าโฆษณา,
impressions = เพจวิวร้าน (shop PV), clicks = คลิกสินค้า (product clicks)
— ให้ฐานเดียวกับ lazada-dashboard-sync (BA) และ tiktok-dashboard-sync (Compass)
ไม่งั้น Shopee จะโชว์แค่ยอดจากแอด แล้วดูต่ำกว่าช่องอื่นทั้งที่ขายได้มากกว่า

หมายเหตุ: key-metrics ย้อนได้แค่ 7/30 วัน → วันเก่ากว่า 30 วันยังใช้ยอดจากแอด (log เตือนไว้)

Usage:
  python3 shopee-dashboard-sync.py            # sync ทุกอย่าง 90 วัน
  python3 shopee-dashboard-sync.py 30         # 30 วัน
  python3 shopee-dashboard-sync.py 90         # 3 เดือน
  python3 shopee-dashboard-sync.py 180        # 6 เดือน (2 รอบ × 90 วัน)
  python3 shopee-dashboard-sync.py metrics    # เฉพาะ daily metrics
  python3 shopee-dashboard-sync.py products   # เฉพาะ products
  python3 shopee-dashboard-sync.py campaigns  # เฉพาะ campaigns
"""
import asyncio, json, os, shutil, sys, tempfile, time, datetime, urllib.request, urllib.parse
import browser_cookie3
from sync_security import load_sync_secret
import pytz

CHROME_PROFILE = os.path.expanduser(
    "~/Library/Application Support/Google/Chrome/Profile 47/Cookies"
)
DASHBOARD_URL = "https://fuxian-dashboard-delta.vercel.app/api/sync/push"
SYNC_SECRET = load_sync_secret()
LOG_FILE = os.path.expanduser("~/Fahsai/automation/shopee-dashboard-sync.log")
BKK = pytz.timezone("Asia/Bangkok")
UNIT = 100_000

# ─── Helpers ─────────────────────────────────────────────────────────────────

def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def get_pw_cookies():
    tmp = tempfile.mktemp(suffix=".db")
    shutil.copy2(CHROME_PROFILE, tmp)
    try:
        jar = browser_cookie3.chrome(cookie_file=tmp, domain_name=".shopee.co.th")
        return [
            {"name": c.name, "value": c.value,
             "domain": c.domain if c.domain.startswith(".") else "." + c.domain,
             "path": c.path or "/"}
            for c in jar
        ]
    finally:
        os.unlink(tmp)


def push(type_, data, preserve=None):
    """preserve = ฟิลด์ที่ห้ามให้ 0 เขียนทับของเดิม (ใช้ตอนดึงมาได้ไม่ครบ)"""
    if not SYNC_SECRET:
        raise RuntimeError("SYNC_SECRET must be configured in the environment or macOS Keychain")
    if not data:
        log(f"  skip push {type_} (empty)")
        return
    payload = {"type": type_, "data": data}
    if preserve:
        payload["preserve"] = preserve
    body = json.dumps(payload).encode()
    req = urllib.request.Request(DASHBOARD_URL, data=body, headers={
        "Content-Type": "application/json",
        "x-sync-secret": SYNC_SECRET,
    })
    resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
    log(f"  → dashboard [{type_}]: saved={resp.get('saved',0)}")
    return resp


# ─── Playwright fetch ─────────────────────────────────────────────────────────

async def fetch_shopee_data(days: int) -> dict:
    """ค่าแอดรายวัน — ขับ Chrome ตัวจริงก่อน ถ้าเซสชันเสียค่อยถอยไปใช้คุกกี้

    เคยเจอ 19 ก.ย.: tab ของ chrome-use หลุด แล้วซิงค์ขึ้นแดชบอร์ดว่าง ๆ ทั้งวัน
    โดยที่ล็อกอิน Shopee ยังดีอยู่ — ห้ามปล่อยให้ข้อมูลหายเพราะเบราว์เซอร์เอ๋อ
    """
    try:
        return await fetch_shopee_data_chrome(days)
    except Exception as exc:
        log(f"  หน้าโฆษณาผ่าน Chrome ไม่ได้ ({type(exc).__name__}) — ถอยไปอ่านด้วยคุกกี้ร้าน")
        return await fetch_shopee_data_playwright(days)


async def fetch_shopee_data_chrome(days: int) -> dict:
    from dashboard_chrome import fetch_json
    now = datetime.datetime.now(BKK)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(days=days)
    finish = now.replace(hour=23, minute=59, second=59)
    page = ("https://seller.shopee.co.th/portal/marketing/pas/index"
            f"?source_page_id=1&from={int(start.timestamp())}&to={int(finish.timestamp())}"
            "&type=new_cpc_homepage&group=custom&offset=455")
    response = await asyncio.to_thread(fetch_json, page, "get_time_graph")
    data = response.get("data") or {}
    return {"slots": data.get("report_by_time", []), "aggregate": data.get("report_aggregate") or {}, "products": [], "campaigns": []}


async def fetch_business_insights(days: int) -> dict:
    """ยอดทั้งร้าน — ขับ Chrome ตัวจริงก่อน ถ้าเซสชันเสียค่อยถอยไปใช้คุกกี้"""
    try:
        return await fetch_business_insights_chrome(days)
    except Exception as exc:
        log(f"  ยอดร้านผ่าน Chrome ไม่ได้ ({type(exc).__name__}) — ถอยไปอ่านด้วยคุกกี้ร้าน")
        return await fetch_business_insights_playwright(days)


async def fetch_business_insights_chrome(days: int) -> dict:
    from dashboard_chrome import fetch_json
    end = datetime.datetime.now(BKK).replace(hour=0, minute=0, second=0, microsecond=0)
    period = "past7days" if days <= 7 else "past30days"
    span = 7 if days <= 7 else 30
    page = "https://seller.shopee.co.th/datacenter/overview"
    query = {"period": period, "start_time": int((end - datetime.timedelta(days=span)).timestamp()), "end_time": int(end.timestamp())}
    for attempt in range(2):
        try:
            body = await asyncio.to_thread(fetch_json, f"{page}?_r={int(time.time() * 1000)}", "key-metrics", query)
            break
        except RuntimeError as exc:
            log(f"  Business Insights รอบ {attempt+1}: {str(exc)[:100]}")
            if attempt:
                raise
            await asyncio.sleep(2)
    query = {"period": "real_time", "start_time": int(end.timestamp()), "end_time": int(datetime.datetime.now(BKK).timestamp())}
    # เปิด URL เดิมซ้ำทันที = หน้าไม่ยิง key-metrics ใหม่ แล้วยอดวันนี้หายเงียบ (16 ธ.ค. 69) → เติมพารามิเตอร์ให้โหลดใหม่จริง + ลองซ้ำ
    today_body = {}
    for attempt in range(1, 4):
        try:
            today_body = await asyncio.to_thread(fetch_json, f"{page}?_r={int(time.time() * 1000)}", "key-metrics", query)
            if today_body.get("code") == 0:
                break
            log(f"  ยอดวันนี้ ครั้งที่ {attempt}/3: code={today_body.get('code')}")
        except Exception as exc:
            log(f"  ยอดวันนี้ ครั้งที่ {attempt}/3 ไม่ได้: {str(exc)[:120]}")
        await asyncio.sleep(3)
    return parse_business_insights(body, today_body, end, period)


async def fetch_shopee_data_playwright(days: int) -> dict:
    """
    เปิด Shopee PAS dashboard ด้วย Playwright แล้ว intercept:
    - get_time_graph  → daily metrics
    - list_item_product_performance → product performance
    - product/get     → campaign + ads detail
    - report/get      → aggregate summary
    """
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    now = datetime.datetime.now(BKK)
    from_ts = int((now - datetime.timedelta(days=days)).replace(hour=0, minute=0, second=0).timestamp())
    to_ts = int(now.timestamp())

    # group=custom unlocks full date range (group=yesterday = only 1 day)
    target = (
        f"https://seller.shopee.co.th/portal/marketing/pas/index"
        f"?source_page_id=1&from={from_ts}&to={to_ts}"
        f"&type=new_cpc_homepage&group=custom&offset=455"
    )
    log(f"  Playwright: {days}d [{datetime.datetime.fromtimestamp(from_ts,BKK).date()} → {datetime.datetime.fromtimestamp(to_ts,BKK).date()}]")

    raw_slots = []
    products_raw = []
    campaigns_raw = []
    report_aggregate = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        )
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900}
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()

        async def on_resp(resp):
            url = resp.url
            try:
                if "get_time_graph" in url:
                    b = json.loads(await resp.text())
                    if b.get("code") == 0:
                        raw_slots.extend(b["data"].get("report_by_time", []))
                        agg = b["data"].get("report_aggregate")
                        if agg and not report_aggregate:
                            report_aggregate.update(agg)

                elif "list_item_product_performance" in url:
                    b = json.loads(await resp.text())
                    if b.get("code") == 0:
                        products_raw.extend(b["data"].get("result_list", []))

                elif "product/get" in url:
                    b = json.loads(await resp.text())
                    if b.get("code") == 0:
                        d = b.get("data", {})
                        c = d.get("campaign")
                        if c:
                            campaigns_raw.append({"campaign": c, "ads_list": d.get("ads_list")})

            except Exception as e:
                pass

        page.on("response", on_resp)
        await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(12000)
        await browser.close()

    log(f"  intercepted: {len(raw_slots)} slots, {len(products_raw)} products, {len(campaigns_raw)} campaigns")
    return {
        "slots": raw_slots,
        "products": products_raw,
        "campaigns": campaigns_raw,
        "aggregate": report_aggregate,
    }


# ─── Process: Daily Metrics ───────────────────────────────────────────────────

BI_URL = "https://seller.shopee.co.th/datacenter/overview"
BI_API = "https://seller.shopee.co.th/api/mydata/v3/dashboard/key-metrics/"


async def fetch_business_insights_playwright(days: int) -> dict:
    """ยอดขายทั้งร้านรายวันจาก Business Insights

    period รับแค่ past7days / past30days (ย้อนไกลสุด 30 วัน)
    คืน dict: date_str -> {gmv, orders, visitors, productClicks}
    """
    from playwright.async_api import async_playwright

    period = "past7days" if days <= 7 else "past30days"
    span = 7 if period == "past7days" else 30
    pw_cookies = get_pw_cookies()
    spc = next((c["value"] for c in pw_cookies if c["name"] == "SPC_CDS"), "")
    end = datetime.datetime.now(BKK).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - datetime.timedelta(days=span)

    def q(period_, s, e):
        return urllib.parse.urlencode({
            "SPC_CDS": spc, "SPC_CDS_VER": "2",
            "start_time": int(s.timestamp()), "end_time": int(e.timestamp()),
            "period": period_, "fetag": "fetag",
        })

    # past7/30days ให้ถึงแค่เมื่อวาน → ขอ real_time มาต่อยอดของวันนี้ (ยอดเดินอยู่)
    query = q(period, start, end)
    query_today = q("real_time", end, datetime.datetime.now(BKK))

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"]
        )
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900}
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()
        # ต้องเปิดหน้าจริงก่อน — ยิง API เปล่า ๆ โดนเด้ง login
        await page.goto(BI_URL, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(3000)
        try:
            headers = {"referer": BI_URL, "accept": "application/json"}
            body = await (await ctx.request.get(f"{BI_API}?{query}", headers=headers)).json()
            try:
                today_body = await (await ctx.request.get(f"{BI_API}?{query_today}", headers=headers)).json()
            except Exception:
                today_body = {}
        finally:
            await browser.close()

    return parse_business_insights(body, today_body, end, period)


def parse_business_insights(body, today_body, end, period):
    if body.get("code") != 0:
        raise Exception(f"Business Insights: {body.get('msg')} (login หลุด? SPC_CDS เปลี่ยน?)")

    res = body.get("result") or {}

    def series(key):
        return {int(pt["timestamp"]): pt.get("value", 0)
                for pt in (res.get(key) or {}).get("points", [])}

    # ยอดชุด "ทำการสั่งซื้อ" (place_*) = ตัวเดียวกับหน้าหลัก Seller Centre และตรงกับจำนวนออเดอร์ที่เข้าจริง
    # เดิมใช้ paid_* → COD ที่ยังไม่ถึงมือลูกค้าไม่ถูกนับ ยอดเลยต่ำ/ไม่ตรงทุกวัน (เจ้าของสั่งเปลี่ยน 29 พ.ย. 69)
    # 4 ธ.ค. 69 เจ้าของสั่งเปลี่ยนอีกรอบ: ใช้ชุด "ยืนยันแล้ว" (confirmed_*) = แท็บยืนยันแล้ว ช่องยอดขาย ในหน้า Business Insights
    # ชุดนี้นับ COD ที่ยืนยันแล้วด้วย (ต่างจาก paid_*) แต่ไม่นับออเดอร์ที่ยังไม่จ่าย/ยกเลิกก่อนยืนยัน (ต่างจาก place_*)
    # Shopee ไม่ส่ง confirmed_* มา → ถอยไป place_* แล้วค่อย paid_* (ชุดเดียวกันทั้ง gmv และ orders ห้ามผสม)
    prefix = next((p for p in ("confirmed", "place", "paid") if series(p + "_gmv")), "confirmed")
    gmv, orders = series(prefix + "_gmv"), series(prefix + "_orders")
    # views = เพจวิว, clicks = คลิกสินค้า — ต้องเป็นฐาน "จำนวนครั้ง" ทั้งคู่
    # (shop_uv เป็น unique visitor ซึ่งน้อยกว่าจำนวนคลิก → CTR ทะลุ 100%)
    views, prod_clicks = series("shop_pv"), series("product_clicks")

    daily = {}
    for ts, v in gmv.items():
        ds = datetime.datetime.fromtimestamp(ts, tz=BKK).strftime("%Y-%m-%d")
        daily[ds] = {
            "gmv": float(v or 0),
            "orders": int(orders.get(ts, 0) or 0),
            "views": int(views.get(ts, 0) or 0),
            "productClicks": int(prod_clicks.get(ts, 0) or 0),
        }
    # วันนี้ (ยอดยังเดินอยู่) — ใช้ค่ารวมของ real_time ไม่ใช่ points รายชั่วโมง
    tres = (today_body or {}).get("result") or {}
    tprefix = next((p for p in ("confirmed", "place", "paid") if p + "_gmv" in tres), "confirmed")
    gmv_key, orders_key = tprefix + "_gmv", tprefix + "_orders"
    if (today_body or {}).get("code") == 0 and (tres.get(gmv_key) or {}).get("value") is not None:
        def val(key):
            return (tres.get(key) or {}).get("value", 0) or 0
        daily[end.strftime("%Y-%m-%d")] = {
            "gmv": float(val(gmv_key)),
            "orders": int(val(orders_key)),
            "views": int(val("shop_pv")),
            "productClicks": int(val("product_clicks")),
        }

    log(f"  Business Insights: {len(daily)} วัน ({period}+วันนี้) ยอดทั้งร้าน [{prefix}] ฿{sum(d['gmv'] for d in daily.values()):,.2f}")
    return daily


def merge_shop_totals(metrics: list, bi: dict) -> list:
    """แทนยอดจากแอดด้วยยอดทั้งร้าน เฉพาะวันที่ Business Insights ครอบคลุม

    ยอดจากแอดย้ายไปเก็บใน adsGmv/adsOrders/adsImpressions/adsClicks (ยังดู ROAS โฆษณาได้)
    วันที่ BI ไม่มี (เก่ากว่า 30 วัน) ปล่อยเป็นยอดจากแอดเหมือนเดิม
    """
    by_date = {m["date"]: m for m in metrics}

    for ds, b in bi.items():
        m = by_date.get(ds)
        if m is None:
            # วันที่ไม่ได้ยิงแอดเลย — แอดไม่มี slot แต่ร้านยังขายได้ ต้องนับด้วย
            m = by_date[ds] = {"date": ds, "adSpend": 0, "gmv": 0, "orders": 0,
                               "clicks": 0, "impressions": 0, "checkout": 0,
                               "cpc": 0, "cr": 0, "directGmv": 0, "directOrders": 0}
        m["adsGmv"], m["adsOrders"] = m["gmv"], m["orders"]
        m["adsImpressions"], m["adsClicks"] = m["impressions"], m["clicks"]
        m["gmv"], m["orders"] = b["gmv"], b["orders"]
        m["impressions"], m["clicks"] = b["views"], b["productClicks"]
        m["ctr"] = (m["clicks"] / m["impressions"] * 100) if m["impressions"] else 0
        m["roas"] = (m["gmv"] / m["adSpend"]) if m["adSpend"] else 0
        m["aov"] = (m["gmv"] / m["orders"]) if m["orders"] else 0

    # ยอดขายจากแอด (broad GMV ของ Shopee Ads) — วันที่ BI ไม่มี gmv ยังเป็นยอดจากแอดอยู่แล้ว
    for m in by_date.values():
        m.setdefault("adsGmv", m["gmv"])
        m.setdefault("adsOrders", m["orders"])

    return sorted(by_date.values(), key=lambda x: x["date"])


def process_daily_metrics(slots: list) -> list:
    daily: dict = {}
    for s in slots:
        ts = int(s.get("key", 0))
        if not ts:
            continue
        dt = datetime.datetime.fromtimestamp(ts, tz=BKK)
        ds = dt.strftime("%Y-%m-%d")
        m = s.get("metrics", {})
        if ds not in daily:
            daily[ds] = {
                "date": ds, "adSpend": 0, "gmv": 0, "orders": 0,
                "clicks": 0, "impressions": 0,
                "checkout": 0, "cpc": 0, "cr": 0,
                "directGmv": 0, "directOrders": 0,
            }
        d = daily[ds]
        d["adSpend"]     += m.get("cost", 0) / UNIT
        d["gmv"]         += m.get("broad_gmv", 0) / UNIT
        d["orders"]      += m.get("broad_order", 0)
        d["clicks"]      += m.get("click", 0)
        d["impressions"] += m.get("impression", 0)
        d["checkout"]    += m.get("checkout", 0)
        d["directGmv"]   += m.get("direct_gmv", 0) / UNIT
        d["directOrders"]+= m.get("direct_order", 0)

    result = []
    for d in sorted(daily.values(), key=lambda x: x["date"]):
        if d["impressions"] > 0:
            d["ctr"] = d["clicks"] / d["impressions"] * 100
        if d["adSpend"] > 0:
            if d["gmv"] > 0:
                d["roas"] = d["gmv"] / d["adSpend"]
            d["cpc"] = d["adSpend"] / d["clicks"] if d["clicks"] else 0
        d["aov"] = d["gmv"] / d["orders"] if d["orders"] else 0
        result.append(d)

    return result


# ─── Process: Products ────────────────────────────────────────────────────────

def process_products(products_raw: list) -> list:
    result = []
    for p in products_raw:
        r = p.get("report", {})
        result.append({
            "item_id": p.get("item_id", ""),
            "name": p.get("name", ""),
            "image_url": f"https://cf.shopee.co.th/file/{p.get('image', '')}" if p.get("image") else None,
            "traits": p.get("trait_list", []),
            # Performance
            "gmv": r.get("broad_gmv", 0) / UNIT,
            "directGmv": r.get("direct_gmv", 0) / UNIT,
            "orders": r.get("broad_order", 0),
            "directOrders": r.get("direct_order", 0),
            "adSpend": r.get("cost", 0) / UNIT,
            "clicks": r.get("click", 0),
            "impressions": r.get("impression", 0),
            "ctr": r.get("ctr", 0) * 100,
            "roas": r.get("broad_roi", 0),
            "directRoas": r.get("direct_roi", 0),
            "cr": r.get("cr", 0) * 100,
            "cpc": r.get("cpc", 0) / UNIT,
            "checkout": r.get("checkout", 0),
            "checkoutRate": r.get("checkout_rate", 0) * 100,
        })

    # Sort by GMV
    result.sort(key=lambda x: x["gmv"], reverse=True)
    return result


# ─── Process: Campaigns ───────────────────────────────────────────────────────

def process_campaigns(campaigns_raw: list, aggregate: dict) -> list:
    result = []
    for entry in campaigns_raw:
        c = entry.get("campaign", {})
        summary = c.get("summary", {})
        # Get metrics from summary or aggregate
        metrics = summary.get("metrics", aggregate)
        result.append({
            "id": c.get("campaign_id", ""),
            "name": c.get("name", ""),
            "state": c.get("state", "unknown"),
            "biddingStrategy": c.get("bidding_strategy", ""),
            "startTime": c.get("start_time", 0),
            "endTime": c.get("end_time", 0),
            "dailyBudget": c.get("daily_budget", 0) / UNIT if c.get("daily_budget") else 0,
            "totalBudget": c.get("total_budget", 0) / UNIT if c.get("total_budget") else 0,
            "productPlacement": c.get("product_placement", ""),
            "productSelection": c.get("product_selection", ""),
            # Performance (from aggregate or summary)
            "gmv": metrics.get("broad_gmv", 0) / UNIT,
            "orders": metrics.get("broad_order", 0),
            "adSpend": metrics.get("cost", 0) / UNIT,
            "clicks": metrics.get("click", 0),
            "impressions": metrics.get("impression", 0),
            "roas": metrics.get("broad_roi", 0),
            "ctr": metrics.get("ctr", 0) * 100 if metrics.get("ctr", 0) <= 1 else metrics.get("ctr", 0),
            "cpc": metrics.get("cpc", 0) / UNIT,
            "cr": metrics.get("cr", 0) * 100,
            "checkout": metrics.get("checkout", 0),
        })
    return result


# ─── Product Catalog (full: stock, price, stats) ─────────────────────────────

PRODUCT_PAGE = "https://seller.shopee.co.th/portal/product/list/all"
PRODUCT_PAGE_SIZE = 48  # Shopee ปฏิเสธ page_size เกิน 48 (code 1000100018)


def _swap_query(url: str, **params) -> str:
    """เปลี่ยนค่าใน query string ของ URL ที่ก๊อปมาจากหน้าเว็บ (คง SPC_CDS เดิมไว้)"""
    parts = urllib.parse.urlsplit(url)
    query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    query.update({k: str(v) for k, v in params.items()})
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


async def fetch_product_catalog() -> list:
    """ดึงสินค้า *ทุกหน้า* จาก /portal/product/list/all

    หน้าเว็บโหลดมาให้แค่ page_size=12 — ถ้ารอ intercept หน้าแรกอย่างเดียว
    จะได้ 12 ตัวแล้ว push ไปลบสินค้าที่เหลือทิ้งทั้งกระดาน (ร้านมีจริง ~108 ตัว,
    เจอ 21 ก.ย. 69) จึงต้องยิง API ต่อเองทีละหน้าจนหมด
    ดึงไม่ครบ = โยน error ให้ข้างบนข้ามการ push ดีกว่าเขียนทับด้วยของไม่ครบ
    """
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    list_url = None
    perf_url = None
    all_products = []
    all_perf = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900}
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()

        def on_req(req):
            nonlocal list_url, perf_url
            if "get_product_list?" in req.url and list_url is None:
                list_url = req.url
            elif "get_product_performance_info" in req.url and perf_url is None:
                perf_url = req.url

        page.on("request", on_req)
        try:
            await page.goto(PRODUCT_PAGE, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(10000)
            if not list_url:
                raise RuntimeError("ไม่เจอ API รายการสินค้า — ล็อกอินร้านหลุดหรือหน้าเปลี่ยน")

            headers = {"referer": PRODUCT_PAGE, "accept": "application/json"}

            async def get_json(url):
                body = await (await ctx.request.get(url, headers=headers)).json()
                if body.get("code") != 0:
                    raise RuntimeError(f"Shopee ตอบ code={body.get('code')} ระหว่างดึงรายการสินค้า")
                return body.get("data") or {}

            for page_number in range(1, 60):  # กันวนไม่รู้จบ = 2,880 สินค้า
                data = await get_json(_swap_query(
                    list_url, page_number=page_number, page_size=PRODUCT_PAGE_SIZE))
                products = data.get("products") or []
                all_products.extend(products)
                if len(products) < PRODUCT_PAGE_SIZE:
                    break
            else:
                raise RuntimeError("สินค้ามากผิดปกติ — หยุดไว้ก่อน ไม่ push ของไม่ครบ")

            if perf_url:
                ids = [str(p.get("id", "")) for p in all_products if p.get("id")]
                for i in range(0, len(ids), PRODUCT_PAGE_SIZE):
                    chunk = ids[i:i + PRODUCT_PAGE_SIZE]
                    try:
                        data = await get_json(_swap_query(perf_url, product_ids=",".join(chunk)))
                    except Exception as exc:
                        # สถิติขายเป็นของแถม — ขาดได้ แต่ห้ามทำให้รายชื่อสินค้าหาย
                        log(f"  สถิติสินค้าบางส่วนดึงไม่ได้: {type(exc).__name__}")
                        break
                    all_perf.update(data.get("performance") or {})
        finally:
            await browser.close()

    log(f"  catalog: {len(all_products)} products, {len(all_perf)} perf records")

    # Attach performance to each product
    # NOTE: all_perf มาจาก json.loads → key เป็น string เสมอ ต้องลอง str ก่อน int
    for p in all_products:
        pid = str(p.get("id", p.get("item_id", "")))
        p["_perf"] = all_perf.get(pid) or all_perf.get(int(pid) if pid.isdigit() else pid) or {}

    return all_products


def process_product_catalog(catalog: list, ads_products: list) -> list:
    """แปลง product catalog + ads performance → dashboard format"""
    # Build ads lookup by item_id
    ads_map = {}
    for ap in ads_products:
        r = ap.get("report", {})
        pid = str(ap.get("item_id", ""))
        ads_map[pid] = {
            "ads_gmv": r.get("broad_gmv", 0) / UNIT,
            "ads_orders": r.get("broad_order", 0),
            "ads_spend": r.get("cost", 0) / UNIT,
            "ads_clicks": r.get("click", 0),
            "ads_impressions": r.get("impression", 0),
            "ads_roas": r.get("broad_roi", 0),
            "ads_ctr": r.get("ctr", 0) * 100,
            "ads_cpc": r.get("cpc", 0) / UNIT,
        }

    result = []
    for p in catalog:
        pid = str(p.get("id", ""))
        perf = p.get("_perf", {})
        ads = ads_map.get(pid, {})
        price = float(p.get("price_detail", {}).get("selling_price_min") or 0)
        stock = p.get("stock_detail", {}).get("total_available_stock", 0)
        sold_total = p.get("statistics", {}).get("sold_count", 0)
        l30d_sales = perf.get("l30d_sales", 0)
        l30d_impression = perf.get("l30d_impression", 0)
        l30d_conversion = perf.get("l30d_conversion", 0)
        image = p.get("cover_image", "")

        result.append({
            "item_id": pid,
            "name": p.get("name", ""),
            "image_url": f"https://cf.shopee.co.th/file/{image}" if image else None,
            "price": price,
            "stock": stock,
            "soldTotal": sold_total,
            "l30dSales": l30d_sales,
            "l30dImpressions": l30d_impression,
            "l30dConversion": round(l30d_conversion * 100, 2),
            # Ads performance (from PAS)
            "gmv": ads.get("ads_gmv", 0),
            "orders": ads.get("ads_orders", 0),
            "adSpend": ads.get("ads_spend", 0),
            "clicks": ads.get("ads_clicks", 0),
            "impressions": ads.get("ads_impressions", 0),
            "roas": ads.get("ads_roas", 0),
            "ctr": ads.get("ads_ctr", 0),
            "cpc": ads.get("ads_cpc", 0),
        })

    result.sort(key=lambda x: x["gmv"] or x["l30dSales"] * x["price"], reverse=True)
    return result


# ─── Main ─────────────────────────────────────────────────────────────────────

async def sync_days(days: int, mode: str = "all"):
    """Sync data for given number of days. For 180d, does 2×90d fetches."""

    async def safe_ads(fetch, *args):
        try:
            return await fetch(*args)
        except Exception as exc:
            log(f"  ads unavailable: {type(exc).__name__}; continue other sources")
            return {"slots": [], "products": [], "campaigns": [], "aggregate": {}}

    d = await safe_ads(fetch_shopee_data, min(days, 90))
    combined_slots = d["slots"]
    combined_products = d["products"]
    combined_campaigns = d["campaigns"]
    aggregate = d["aggregate"]
    if days > 90:
        older = await safe_ads(fetch_shopee_data_range, 91, min(days, 180))
        combined_slots += older["slots"]

    # ยอดทั้งร้าน — ถ้าล่มก็ปล่อยผ่าน ใช้ยอดจากแอดแทน อย่าให้ sync ทั้งตัวพัง
    bi = {}
    if mode in ("all", "metrics"):
        try:
            bi = await fetch_business_insights(days)
        except Exception as e:
            log(f"  ⚠️ Business Insights ล้มเหลว — คงยอดร้านเดิมและรอซิงค์ใหม่: {str(e)[:150]}")

    metrics_pushed = 0
    if mode in ("all", "metrics") and bi:
        metrics = process_daily_metrics(combined_slots)
        if bi:
            metrics = [row for row in merge_shop_totals(metrics, bi) if row["date"] in bi]
            ads_only = [m["date"] for m in metrics if m["date"] not in bi]
            if ads_only:
                log(f"  หมายเหตุ: {len(ads_only)} วันเก่ากว่า 30 วัน ({ads_only[0]}→{ads_only[-1]}) "
                    f"ยังเป็นยอดจากแอด — Business Insights ย้อนได้แค่ 30 วัน")
        # หน้าโฆษณาล่มแต่ยอดขายดึงได้ → ห้ามให้ adSpend=0 ทับของเดิม
        # ไม่งั้นค่าแอดที่เคยถูกต้องหายทั้งเดือน แล้วแดชบอร์ดจะโชว์ค่าแอดผิดเพี้ยน
        ads_missing = not combined_slots
        if ads_missing:
            log("  ⚠️ หน้าโฆษณาไม่ให้ข้อมูลรอบนี้ — คงค่าแอดเดิมไว้ ไม่เขียนทับด้วย 0")
            for m in metrics:  # ยอดขายจากแอดก็ไม่รู้ → None ให้เว็บคงค่าเดิม
                m["adsGmv"] = m["adsOrders"] = None
        log(f"[metrics] {len(metrics)} days ({'ยอดทั้งร้าน' if bi else 'ยอดจากแอด'})")
        push("daily_metrics", metrics, preserve=["adSpend"])
        today_key = str(datetime.datetime.now(BKK).date())
        metrics_pushed = len(metrics) if today_key in bi and combined_slots else 0

    # Always sync full product catalog (stock/price/stats) from product page
    if mode in ("all", "products"):
        try:
            catalog = await fetch_product_catalog()
        except Exception as exc:
            log(f"  catalog unavailable: {type(exc).__name__}")
            catalog = []
        if catalog:
            products = process_product_catalog(catalog, combined_products)
            log(f"[products] {len(products)} items (catalog+ads perf)")
            push("products", products)
        elif combined_products:
            # Fallback: ads-only product data
            products = process_products(combined_products)
            log(f"[products] {len(products)} items (ads only)")
            push("products", products)

    if mode in ("all", "campaigns"):
        campaigns = process_campaigns(combined_campaigns, aggregate)
        log(f"[campaigns] {len(campaigns)} campaigns (aggregate only for now)")
        if campaigns:
            push("campaigns", campaigns)

    return metrics_pushed


async def fetch_shopee_data_range(from_days_ago: int, to_days_ago: int) -> dict:
    """Fetch a specific historical range (days_ago from/to)"""
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    now = datetime.datetime.now(BKK)
    from_ts = int((now - datetime.timedelta(days=to_days_ago)).replace(hour=0, minute=0, second=0).timestamp())
    to_ts   = int((now - datetime.timedelta(days=from_days_ago)).replace(hour=23, minute=59, second=59).timestamp())

    target = (
        f"https://seller.shopee.co.th/portal/marketing/pas/index"
        f"?source_page_id=1&from={from_ts}&to={to_ts}"
        f"&type=new_cpc_homepage&group=custom&offset=455"
    )
    log(f"  Playwright range: {from_days_ago}-{to_days_ago}d ago [{datetime.datetime.fromtimestamp(from_ts,BKK).date()} → {datetime.datetime.fromtimestamp(to_ts,BKK).date()}]")

    raw_slots = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900}
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()

        async def on_resp(resp):
            if "get_time_graph" in resp.url:
                try:
                    b = json.loads(await resp.text())
                    if b.get("code") == 0:
                        raw_slots.extend(b["data"].get("report_by_time", []))
                except:
                    pass

        page.on("response", on_resp)
        await page.goto(target, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(12000)
        await browser.close()

    log(f"  range fetch: {len(raw_slots)} slots")
    return {"slots": raw_slots, "products": [], "campaigns": [], "aggregate": {}}


# ─── Retry state ──────────────────────────────────────────────────────────────
# launchd รัน 08:20 + รอบซ่อม 09:00/20:00 — รอบซ่อมข้ามถ้าวันนี้ดึงสำเร็จแล้ว

STATE_FILE = os.path.expanduser("~/Fahsai/automation/.sync-state/shopee-dashboard-sync.last-success")

def synced_today():
    try:
        with open(STATE_FILE) as f:
            return (f.read().strip() == str(datetime.datetime.now(BKK).date())
                    and time.time() - os.path.getmtime(STATE_FILE) < 3300)
    except OSError:
        return False

def mark_synced():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        f.write(str(datetime.datetime.now(BKK).date()))


async def main():
    args = sys.argv[1:]

    if synced_today() and "--force" not in args:
        log("[sync] ซิงค์สำเร็จภายใน 55 นาที — ข้ามรอบนี้ (ใส่ --force ถ้าต้องการรันซ้ำ)")
        return

    # Parse: "180", "90", "30", "metrics", "products", "campaigns", "all"
    days = 90
    mode = "all"

    for a in args:
        if a.isdigit():
            days = int(a)
        elif a in ("metrics", "products", "campaigns", "all"):
            mode = a

    log(f"[sync] start: days={days} mode={mode}")
    metrics_pushed = await sync_days(days, mode)
    if metrics_pushed:
        mark_synced()
    else:
        log("[sync] ข้อมูลยังไม่ครบทั้งยอดร้านและค่าแอด — ระบบกู้งานจะลองใหม่")
        if mode in ("metrics", "all"):
            # ออกด้วยรหัสไม่ศูนย์ ไม่งั้น recovery/runner.py นับว่าสำเร็จแล้วไม่ลองซ้ำ (17 ธ.ค. 69)
            sys.exit(1)
    log(f"[sync] done ✅")


if __name__ == "__main__":
    asyncio.run(main())
