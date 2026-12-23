#!/usr/bin/env python3
"""
lazada-dashboard-sync.py  v2
ดึงข้อมูล Lazada รายวัน → ส่งเข้าแดชบอร์ด fuxian จาก 2 แหล่ง:

1. Business Advisor (/ba/dashboard) = ยอดขาย "ทั้งร้าน" จริง + ผู้เข้าชม
   endpoint /ba/sycm/lazada/traffic/trendV2.json เป็น GET ธรรมดา (ไม่ใช่ mtop ไม่ติด sign)
   คืน array รายวัน ~30 วันถึงเมื่อวาน: payAmount, payBuyer, uv, sKUVisitor, skuPV
   ⚠️ statDate เป็นเที่ยงคืนโซนจีน (UTC+8) — แปลงวันด้วย Asia/Shanghai ห้ามใช้ BKK
   + วันนี้ (partial) จาก realtime detailV2.json
2. Sponsored Max ads overview = ค่าโฆษณารายวัน (BA ไม่มี ad spend)

merge ต่อวัน: gmv=payAmount (ทั้งร้าน), orders=payBuyer, adSpend จาก ads,
impressions=uv (ผู้เข้าชม), clicks=sKUVisitor (คนเข้าดูสินค้า)
ถ้า BA ล่มรอบนั้น → fallback ยอดจากแอดแบบ v1 (อย่าให้ sync ทั้งตัวพัง)

Usage:
  python3 lazada-dashboard-sync.py        # ย้อนหลัง 7 วัน (default)
  python3 lazada-dashboard-sync.py 30     # ย้อนหลัง 30 วัน (launchd ใช้ตัวนี้)
"""
import asyncio, json, os, shutil, sys, tempfile, time, datetime, urllib.request, urllib.parse
import html as _html  # error มี & < > ต้อง escape ไม่งั้น Telegram ตอบ 400 แล้วแจ้งเตือนหายเงียบ
import browser_cookie3
from sync_security import load_sync_secret
import pytz

CHROME_PROFILE = os.path.expanduser(
    "~/Library/Application Support/Google/Chrome/Profile 47/Cookies"
)
DASHBOARD_URL = "https://fuxian-dashboard-delta.vercel.app/api/sync/push"
SYNC_SECRET = load_sync_secret()
LOG_FILE = os.path.expanduser("~/Fahsai/automation/lazada-dashboard-sync.log")
TG_ENV = os.path.expanduser("~/.config/fb-content/telegram-mkp.env")  # บอทแจ้งเตือนงาน marketplace (@Fuxian_MKPbot)
BKK = pytz.timezone("Asia/Bangkok")
PLATFORM = "lazada"

OVERVIEW_PATH = "/sponsor/solutions/performance/report/overview.json"
TARGET_URL = "https://sellercenter.lazada.co.th/sponsor/solutions/ads/productads/#!/overview"

BA_URL = "https://sellercenter.lazada.co.th/ba/dashboard"
BA_TREND = "https://sellercenter.lazada.co.th/ba/sycm/lazada/traffic/trendV2.json"
BA_REALTIME = ("https://sellercenter.lazada.co.th/ba/sycm/lazada/faas/dashboard/realtime/key/detailV2.json"
               "?indexCode=revenue%2CuvNew%2Cbuyers%2CpvNew%2Corders%2CconversionRate")
CN = pytz.timezone("Asia/Shanghai")  # statDate ของ BA เป็นเที่ยงคืน UTC+8


# ─── Helpers ─────────────────────────────────────────────────────────────────

def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def load_env(path):
    d = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k] = v.strip('"').strip("'")
    return d


def send_telegram(text: str):
    try:  # กันแจ้งเตือน ⚠️/❌ เรื่องเดิมสแปมกลุ่มแจ้งปัญหา (alert_dedupe.py)
        import importlib.util as _ilu, os as _os
        _sp = _ilu.spec_from_file_location("alert_dedupe", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "alert_dedupe.py"))
        _ad = _ilu.module_from_spec(_sp); _sp.loader.exec_module(_ad)
        if _ad.suppress(text, __file__):
            log("  telegram: ข้ามแจ้งเตือนซ้ำ (เตือนเรื่องนี้ไปแล้วภายใน %d นาที)" % _ad.WINDOW_MIN)
            return
    except Exception:
        pass
    try:
        creds = load_env(TG_ENV)
        data = json.dumps({
            "chat_id": creds["TELEGRAM_CHAT_ID"], "text": text, "parse_mode": "HTML",
        }).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{creds['TELEGRAM_BOT_TOKEN']}/sendMessage",
            data=data, headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=20)
    except Exception as e:
        log(f"  telegram failed: {e}")


def get_pw_cookies():
    tmp = tempfile.mktemp(suffix=".db")
    shutil.copy2(CHROME_PROFILE, tmp)
    try:
        jar = browser_cookie3.chrome(cookie_file=tmp, domain_name=".lazada.co.th")
        return [
            {"name": c.name, "value": c.value,
             "domain": c.domain if c.domain.startswith(".") else "." + c.domain,
             "path": c.path or "/"}
            for c in jar
        ]
    finally:
        os.unlink(tmp)


def push(type_, data):
    if not SYNC_SECRET:
        raise RuntimeError("SYNC_SECRET must be configured in the environment or macOS Keychain")
    if not data:
        log(f"  skip push {type_} (empty)")
        return
    body = json.dumps({"type": type_, "data": data, "platform": PLATFORM, "preserve": ["adSpend"] if type_ == "daily_metrics" else []}).encode()
    req = urllib.request.Request(DASHBOARD_URL, data=body, headers={
        "Content-Type": "application/json",
        "x-sync-secret": SYNC_SECRET,
    })
    resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
    log(f"  → dashboard [{type_}] platform={PLATFORM}: saved={resp.get('saved', 0)}")
    return resp


# ─── Playwright: ดึง overview ทีละวัน ────────────────────────────────────────

def _swap_dates(url: str, d: str) -> str:
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    params["startDate"] = [d]
    params["endDate"] = [d]
    params["lastStartDate"] = [d]
    new_query = urllib.parse.urlencode({k: v[0] for k, v in params.items()})
    return parsed._replace(query=new_query).geturl()


async def fetch_daily_series(days: int) -> list:
    from dashboard_chrome import command, evaluate, scratch_session, end_session
    # 11 ธ.ค. 69: เซสชันชื่อเดิมเกาะแท็บค้าง → ดักคำขอไม่ได้เลย (0 รายการ) ทั้งที่ล็อกอินโฆษณาปกติ
    # = ค่าโฆษณาไม่เข้า dashboard · ใช้ชื่อใหม่ทุกรอบแล้วปิดทิ้ง (แบบเดียวกับ lazada-cancel-sync)
    session = scratch_session("lazada-dashboard-sync")
    try:
        return await _fetch_daily_series(days, session, command, evaluate)
    finally:
        await asyncio.to_thread(end_session, session)


async def _fetch_daily_series(days, session, command, evaluate):
    await asyncio.to_thread(command, 'open', TARGET_URL, session=session)
    template = None
    for _ in range(15):
        data = await asyncio.to_thread(command, 'network', 'requests', '--filter', OVERVIEW_PATH, session=session)
        requests = [r for r in data.get('requests', []) if r.get('status') == 200 and OVERVIEW_PATH in r.get('url', '')]
        if requests:
            template = requests[-1]['url']
            break
        await asyncio.sleep(2)
    if not template:
        raise RuntimeError('Lazada ads request unavailable; check login')
    now = datetime.datetime.now(BKK)
    dates = [(now - datetime.timedelta(days=i)).strftime('%Y-%m-%d') for i in range(1, min(days,30) + 1)]
    urls = [_swap_dates(template, d) for d in dates]
    script = """(async()=>{const out=[];for(const url of %s){const r=await fetch(url);out.push(await r.json());}return out;})()""" % json.dumps(urls)
    bodies = await asyncio.to_thread(evaluate, script, session)
    rows = []
    if len(bodies) != len(dates):
        raise RuntimeError('Incomplete Lazada ad dates')
    for date, body in zip(dates, bodies):
        overview = (body.get('result') or {}).get('reportOverview')
        if not body.get('success') or overview is None:
            raise RuntimeError('Lazada ads daily response incomplete')
        rows.append({'date': date, 'gmv': float(overview.get('revenue') or 0), 'orders': int(overview.get('order') or 0), 'adSpend': float(overview.get('spend') or 0), 'roas': float(overview.get('roi') or 0)})
    return rows


async def fetch_daily_series_playwright(days: int) -> list:
    """โหลดหน้า 1 ครั้งเพื่อจับ URL จริงของ overview.json แล้ววันที่เหลือยิง request ตรง."""
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    now = datetime.datetime.now(BKK)

    # วันที่จะดึง: เมื่อวาน ย้อนหลังไป N วัน (ไม่รวมวันนี้ เพราะยอดยังไม่นิ่ง)
    day_list = [
        (now - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(1, days + 1)
    ]

    template = {"url": None}          # URL จริงของ overview.json (จับจากการโหลดหน้าจริง)
    captured = {}                      # date_str -> overview dict

    def parse_overview(body: dict, d: str):
        ov = body.get("result", {}).get("reportOverview")
        if body.get("success") and ov is not None:
            captured[d] = ov
            return True
        return False

    final_url = ""
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"]
        )
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900},
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()

        first_day = day_list[0]

        async def on_request(request):
            if OVERVIEW_PATH in request.url and template["url"] is None:
                template["url"] = request.url

        async def on_response(response):
            if OVERVIEW_PATH not in response.url:
                return
            try:
                parse_overview(json.loads(await response.text()), first_day)
            except Exception as ex:
                log(f"  [debug] parse error (first load): {ex}")

        page.on("request", on_request)
        page.on("response", on_response)

        # โหลดหน้าจริง 1 ครั้ง (ค่า date ในหน้าจะเป็นช่วง default แต่เราแค่อยากได้ URL จริง)
        try:
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(20000)
        except Exception as ex:
            log(f"  [debug] goto failed: {ex}")
        final_url = page.url

        if template["url"] is None:
            await browser.close()
            is_login = "login" in final_url.lower() or "passport" in final_url.lower()
            hint = "⚠️ redirect ไป login — ต้อง login ใหม่ใน Chrome Profile 47" if is_login else "ไม่พบ request overview.json"
            raise Exception(f"Lazada: จับ URL ไม่ได้ ({hint}) final={final_url[:120]}")

        log(f"  จับ URL overview.json ได้แล้ว — ดึงทีละวันผ่าน request ตรง")
        # ยิงตรงทุกวัน (รวม first_day ใหม่ให้ตรงวันที่ถูกต้อง)
        headers = {
            "Referer": TARGET_URL,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json",
        }
        for d in day_list:
            try:
                resp = await ctx.request.get(_swap_dates(template["url"], d), headers=headers, timeout=30000)
                body = json.loads(await resp.text())
                if parse_overview(body, d):
                    log(f"  ✓ {d}: captured")
                else:
                    log(f"  ✗ {d}: no data (success={body.get('success')})")
            except Exception as ex:
                log(f"  ✗ {d}: error {ex}")

        await browser.close()

    if not captured:
        is_login = "login" in final_url.lower() or "passport" in final_url.lower()
        hint = "⚠️ redirect ไป login — ต้อง login ใหม่ใน Chrome Profile 47" if is_login else "ไม่พบ overview.json"
        raise Exception(f"Lazada: ไม่ได้รับข้อมูลเลย ({hint}) final={final_url[:120]}")

    # แปลงเป็น daily_metrics rows
    rows = []
    for d, ov in sorted(captured.items()):
        spend = float(ov.get("spend", 0) or 0)
        revenue = float(ov.get("revenue", 0) or 0)
        orders = int(ov.get("order", 0) or 0)
        roas = float(ov.get("roi", 0) or 0)
        rows.append({
            "date": d,
            "gmv": revenue,        # ⚠️ ads-attributed revenue (v1)
            "orders": orders,
            "adSpend": spend,
            "roas": roas,
        })
    return rows


# ─── Business Advisor: ยอดทั้งร้าน + ผู้เข้าชม รายวัน ────────────────────────

async def fetch_ba_daily(days: int) -> dict:
    from dashboard_chrome import command, evaluate
    from dashboard_chrome import scratch_session, end_session
    session = scratch_session("lazada-ba")
    try:
        return await _fetch_ba_daily(days, session, command, evaluate)
    finally:
        await asyncio.to_thread(end_session, session)


async def _fetch_ba_daily(days, session, command, evaluate):
    now = datetime.datetime.now(BKK)
    frm = (now - datetime.timedelta(days=min(days, 30))).strftime("%Y-%m-%d")
    to = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    await asyncio.to_thread(command, 'open', BA_URL, session=session)
    url = f"{BA_TREND}?dateType=recent{min(days,30)}&dateRange={frm}%7C{to}"
    script = "(async()=>{const r=await fetch(%s);const t=await fetch(%s);return {trend:await r.json(),realtime:await t.json()};})()" % (json.dumps(url), json.dumps(BA_REALTIME))
    payload = await asyncio.to_thread(evaluate, script, session)
    body = payload['trend']
    data = body.get('data') or {}
    dates = data.get('statDate') or []
    if body.get('code') != 0 or not dates:
        raise RuntimeError('Lazada BA data unavailable; check login')
    result = {}
    for i, ts in enumerate(dates):
        def value(key):
            values = data.get(key) or []
            return (values[i] or 0) if i < len(values) else 0
        ds = datetime.datetime.fromtimestamp(ts / 1000, tz=CN).strftime('%Y-%m-%d')
        result[ds] = {'gmv': float(value('payAmount')), 'buyers': int(value('payBuyer')), 'uv': int(value('uv')), 'skuVisitor': int(value('sKUVisitor')), 'skuPV': int(value('skuPV'))}
    today = (payload['realtime'].get('data') or {}).get('today') or {}
    def val(key):
        return float((today.get(key) or {}).get('value') or 0)
    if val('uvNew') > 0 or val('revenue') > 0:
        ds = str((today.get('statDate') or {}).get('value') or now.strftime('%Y-%m-%d'))[:10]
        result[ds] = {'gmv': val('revenue'), 'buyers': int(val('buyers') or val('payBuyerMP3')), 'uv': int(val('uvNew')), 'skuVisitor': int(val('ipvUv') or val('uvNew')), 'skuPV': int(val('ipv') or val('pvNew'))}
    return result


async def fetch_ba_daily_playwright(days: int) -> dict:
    """เปิดหน้า BA 1 ครั้ง (ตั้ง session/anti-bot cookie) แล้วยิง trendV2 + realtime ตรง
    คืน dict: date_str -> {gmv, buyers, uv, skuVisitor, skuPV}"""
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    now = datetime.datetime.now(BKK)
    frm = (now - datetime.timedelta(days=min(days, 30))).strftime("%Y-%m-%d")
    to = (now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    if days > 30:
        log(f"  [ba] ⚠️ trendV2 ให้ย้อนหลังสุด ~30 วัน — วันที่เก่ากว่านั้นใช้ยอดจากแอด")

    result = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"]
        )
        ctx = await browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900},
        )
        await ctx.add_cookies(pw_cookies)
        page = await ctx.new_page()
        try:
            await page.goto(f"{BA_URL}?dateRange={frm}%7C{to}&dateType=recent{min(days,30)}",
                            wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(12000)
        except Exception as ex:
            log(f"  [ba] goto: {ex}")
        final_url = page.url
        if "login" in final_url.lower() or "passport" in final_url.lower():
            await browser.close()
            raise Exception("Lazada BA: redirect ไป login — ต้อง login ใหม่ใน Chrome Profile 47")

        headers = {"Referer": BA_URL, "Accept": "application/json",
                   "X-Requested-With": "XMLHttpRequest"}

        # 1) เทรนด์รายวัน (ถึงเมื่อวาน)
        resp = await ctx.request.get(
            f"{BA_TREND}?dateType=recent{min(days,30)}&dateRange={frm}%7C{to}",
            headers=headers, timeout=30000)
        body = json.loads(await resp.text())
        d = body.get("data") or {}
        stat = d.get("statDate") or []
        if not (body.get("success") or body.get("code") == 0) or not stat:
            raise Exception(f"Lazada BA: trendV2 ไม่มีข้อมูล (code={body.get('code')})")

        def arr(key):
            a = d.get(key) or []
            return a + [0] * (len(stat) - len(a))

        uv, skuv, skupv = arr("uv"), arr("sKUVisitor"), arr("skuPV")
        pay, buyers = arr("payAmount"), arr("payBuyer")
        for i, ts in enumerate(stat):
            ds = datetime.datetime.fromtimestamp(ts / 1000, tz=CN).strftime("%Y-%m-%d")
            result[ds] = {
                "gmv": float(pay[i] or 0),
                "buyers": int(buyers[i] or 0),
                "uv": int(uv[i] or 0),
                "skuVisitor": int(skuv[i] or 0),
                "skuPV": int(skupv[i] or 0),
            }

        # 2) วันนี้ (partial) จาก realtime — รอบ sync วันถัดไปจะเขียนทับด้วยยอดนิ่งจาก trendV2
        try:
            resp = await ctx.request.get(BA_REALTIME, headers=headers, timeout=30000)
            body = json.loads(await resp.text())
            today = (body.get("data") or {}).get("today") or {}
            gv = lambda k: float(((today.get(k) or {}).get("value")) or 0)
            ds = today.get("statDate", {}).get("value") or now.strftime("%Y-%m-%d")
            if gv("uvNew") > 0 or gv("revenue") > 0:
                result[str(ds)[:10]] = {
                    "gmv": gv("revenue"),
                    "buyers": int(gv("buyers") or gv("payBuyerMP3")),
                    "uv": int(gv("uvNew")),
                    "skuVisitor": int(gv("ipvUv") or gv("uvNew")),
                    "skuPV": int(gv("ipv") or gv("pvNew")),
                }
        except Exception as ex:
            log(f"  [ba] realtime วันนี้ไม่ได้ (ข้าม): {ex}")

        await browser.close()

    if not result:
        raise Exception("Lazada BA: ไม่ได้ข้อมูลเลย")
    return result


# ─── main ────────────────────────────────────────────────────────────────────

# launchd รัน 08:30 + รอบซ่อม 09:10/20:10 — รอบซ่อมข้ามถ้าวันนี้ดึงสำเร็จแล้ว
STATE_FILE = os.path.expanduser("~/Fahsai/automation/.sync-state/lazada-dashboard-sync.last-success")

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


def main():
    days = 7
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        days = int(sys.argv[1])

    if synced_today() and "--force" not in sys.argv:
        log("ซิงค์สำเร็จภายใน 55 นาที — ข้ามรอบนี้ (ใส่ --force ถ้าต้องการรันซ้ำ)")
        return

    log(f"=== Lazada dashboard sync: {days} วัน ===")

    def try3(label, fn):
        last_err = None
        for attempt in range(1, 4):
            try:
                if attempt > 1:
                    log(f"  [{label}] retry {attempt}/3 ...")
                    time.sleep(15)
                return fn(), None
            except Exception as e:
                last_err = e
                log(f"  [{label}] attempt {attempt} failed: {e}")
        return None, last_err

    try:
        ads_rows, ads_err = try3("ads", lambda: asyncio.run(fetch_daily_series(days)))
        ba, ba_err = try3("ba", lambda: asyncio.run(fetch_ba_daily(days)))

        if not ba or not ads_rows:
            raise RuntimeError(f"Lazada incomplete, preserving dashboard: ads={ads_err} / BA={ba_err}")

        # merge ต่อวัน: ยอดทั้งร้านจาก BA, ค่าแอดจาก Sponsored Max
        ads_by_date = {r["date"]: r for r in (ads_rows or [])}
        merged = {}
        for d in sorted(ba or {}):
            a = ads_by_date.get(d, {})
            b = (ba or {}).get(d)
            gmv = b["gmv"] if b else a.get("gmv", 0)
            orders = int(b["buyers"] if b else a.get("orders", 0))
            ad_spend = a.get("adSpend", 0)
            imp = int(b["uv"]) if b else 0
            clk = int(b["skuVisitor"]) if b else 0
            merged[d] = {
                "date": d,
                "gmv": gmv,
                "orders": orders,
                "adSpend": ad_spend,
                "roas": (gmv / ad_spend) if ad_spend > 0 else 0,
                "impressions": imp,
                "clicks": clk,
                "ctr": (clk / imp * 100) if imp > 0 else 0,
                # ยอดขายจากแอด (Sponsored Max revenue) — ไม่มีข้อมูลแอดวันนั้น = None (เว็บคงค่าเดิม)
                "adsGmv": float(a.get("gmv", 0) or 0) if d in ads_by_date else None,
                "adsOrders": int(a.get("orders", 0) or 0) if d in ads_by_date else None,
            }
        rows = list(merged.values())

        log(f"ได้ข้อมูล {len(rows)} วัน (BA {len(ba or {})} / ads {len(ads_by_date)}) — กำลัง push...")
        if push("daily_metrics", rows).get("saved") != len(rows):
            raise RuntimeError("Lazada dashboard saved an incomplete batch")
        total_gmv = sum(r["gmv"] for r in rows)
        total_spend = sum(r["adSpend"] for r in rows)
        total_uv = sum(int(b["uv"]) for b in (ba or {}).values())
        src = "ทั้งร้าน (BA)" if ba else "จากแอด (fallback)"
        log(f"เสร็จ ✓ GMV {src} ฿{total_gmv:,.2f} / ค่าแอดที่ดึงใหม่ ฿{total_spend:,.2f} (ยังไม่รวมยอดเดิมที่เก็บไว้เมื่อ API ส่ง 0) / ผู้เข้าชม {total_uv:,} UV ({len(rows)} วัน)")

        if ba_err:
            send_telegram(f"⚠️ lazada-dashboard-sync: BA ล้มเหลว (ใช้ยอดแอดแทนรอบนี้):\n<code>{_html.escape(str(ba_err))[:1500]}</code>")
        if ads_err:
            send_telegram(f"⚠️ lazada-dashboard-sync: Ads ล้มเหลว (adSpend=0 รอบนี้):\n<code>{_html.escape(str(ads_err))[:1500]}</code>")

        # mark เฉพาะตอนได้ครบทั้งสองแหล่ง — ให้รอบซ่อม 09:10/20:10 ลองใหม่ถ้าแหล่งใดพัง
        if rows and not ads_err and not ba_err:
            mark_synced()
    except Exception as e:
        log(f"ERROR: {e}")
        send_telegram(f"⚠️ lazada-dashboard-sync error:\n<code>{_html.escape(str(e))[:1500]}</code>")
        sys.exit(1)


if __name__ == "__main__":
    main()
