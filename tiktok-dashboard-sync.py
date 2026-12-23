#!/usr/bin/env python3
"""
tiktok-dashboard-sync.py  v2
ดึงข้อมูล TikTok รายวัน → ส่งเข้าแดชบอร์ด fuxian จาก 2 แหล่ง:

1. Compass (การวิเคราะห์ร้านค้า /compass/data-overview) = ยอดขาย "ทั้งร้าน" จริง
   + ผู้เข้าชม/เห็นสินค้า/กดดูสินค้า (us_overview_day_trend)
   วิธี: natural-nav เปิด date picker แล้วกด preset "7/30 วันที่ผ่านมา" ให้ browser
   sign request เอง (endpoint มี X-Bogus/X-Gnarly แก้ body เองไม่ได้) แล้วดัก response
2. Ads dashboard (post_overview_stat) = ค่าโฆษณารายวัน (Compass ไม่มี ad spend)

merge ต่อวัน: gmv/orders จาก Compass (ทั้งร้าน), adSpend จาก Ads,
impressions = คนเห็นสินค้า (Product Impression UV), clicks = คนกดดูสินค้า (UV)
ถ้า Compass ล่มรอบนั้น → fallback ยอดจากแอดแบบ v1 (อย่าให้ sync ทั้งตัวพัง)

Usage:
  python3 tiktok-dashboard-sync.py        # ย้อนหลัง 7 วัน (default)
  python3 tiktok-dashboard-sync.py 30     # ย้อนหลัง 30 วัน (launchd ใช้ตัวนี้)

หมายเหตุ: Compass preset มีแค่ 7/30 วัน → days > 30 จะได้ยอดทั้งร้านแค่ 30 วันล่าสุด
          วันที่เก่ากว่านั้นใช้ยอดจากแอดแทน (log เตือนไว้)
"""
import asyncio, json, os, shutil, sys, tempfile, time, datetime, urllib.request
import html as _html  # error มี & < > ต้อง escape ไม่งั้น Telegram ตอบ 400 แล้วแจ้งเตือนหายเงียบ
import browser_cookie3
from sync_security import load_sync_secret
import pytz

CHROME_PROFILE = os.path.expanduser(
    "~/Library/Application Support/Google/Chrome/Profile 47/Cookies"
)
DASHBOARD_URL = "https://fuxian-dashboard-delta.vercel.app/api/sync/push"
SYNC_SECRET = load_sync_secret()
LOG_FILE = os.path.expanduser("~/Fahsai/automation/tiktok-dashboard-sync.log")
TG_ENV = os.path.expanduser("~/.config/fb-content/telegram-mkp.env")  # บอทแจ้งเตือนงาน marketplace (@Fuxian_MKPbot)
BKK = pytz.timezone("Asia/Bangkok")
PLATFORM = "tiktok"

STAT_PATH = "post_overview_stat"
TARGET_URL = "https://seller-th.tiktok.com/ads-creation/dashboard?origin=SC_ads_tab_button_PC&mpa=1"

COMPASS_URL = "https://seller-th.tiktok.com/compass/data-overview?shop_region=TH"
# metric ids ของ us_overview_day_trend (ถอดจาก query_translated_snapshot 2026-07-22)
COMPASS_METRICS = {
    "gmv": "4211",          # GMV ทั้งร้าน
    "orders": "4214",       # Orders
    "customers": "4219",    # ลูกค้า
    "refunds": "4205",      # ยอดคืนเงิน
    "visitors": "6071",     # ผู้เข้าชมร้าน
    "pageViews": "6069",    # เพจวิว
    "prodImpUv": "8022",    # คนเห็นสินค้า (Product Impression UV)
    "prodClickUv": "8017",  # คนกดดูสินค้า (Product click UV)
}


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
        jar = browser_cookie3.chrome(cookie_file=tmp, domain_name=".tiktok.com")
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
    payload = {"type": type_, "data": data, "platform": PLATFORM}
    if preserve:
        payload["preserve"] = preserve
    body = json.dumps(payload).encode()
    req = urllib.request.Request(DASHBOARD_URL, data=body, headers={
        "Content-Type": "application/json",
        "x-sync-secret": SYNC_SECRET,
    })
    resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
    log(f"  → dashboard [{type_}] platform={PLATFORM}: saved={resp.get('saved', 0)}")
    return resp


# ─── Playwright: โหลดหน้าครั้งเดียว แล้วยิง API ทีละวัน ──────────────────────

def parse_compass(payload):
    if payload.get('code') != 0:
        raise ValueError('TikTok Compass returned an error')
    result = {}
    for group in payload.get('data') or []:
        for interval in group.get('intervals') or []:
            date = str(interval.get('start_date', ''))[:10]
            rows = interval.get('rows') or []
            if not rows or not date:
                continue
            values = rows[0].get('values') or {}
            if '4211' not in values or '4214' not in values:
                raise ValueError('TikTok Compass sales metrics missing')
            result[date] = {key: _mval(values, metric) for key, metric in COMPASS_METRICS.items()}
    if not result:
        raise ValueError('TikTok Compass returned no daily rows')
    return result


async def prepare_chrome(page, picker, session='tiktok-dashboard-sync'):
    from dashboard_chrome import command, evaluate
    await asyncio.to_thread(command, 'open', page, '--wait-until', 'domcontentloaded', session=session)
    await asyncio.to_thread(command, 'wait', picker, session=session)
    with open(os.path.join(os.path.dirname(__file__), 'tiktok_dashboard_capture.js')) as capture:
        await asyncio.to_thread(evaluate, capture.read(), session)
    return session


# 23 พ.ย. 69: TikTok ขึ้นป๊อปอัป "การอัปเดตการรายงาน การนำทางแบบใหม่" (ks-modal) บังปุ่มเลือกวัน
# → click โดน element_occluded ทุกรอบ ค่าแอดเป็น 0 วัน · ปิดป๊อปอัปที่มองเห็นก่อนกดทุกครั้ง
# 23 พ.ย. 69: TikTok ขึ้นป๊อปอัป "การอัปเดตการรายงาน การนำทางแบบใหม่" (ks-modal, shadow root แบบปิด)
# บังปุ่มเลือกวัน → แอดได้ 0 วันทุกรอบ · element.click() ไม่ได้ผล (หน้าเว็บรับเฉพาะคลิกจริง)
# → หาพิกัดปุ่มปิดที่อยู่ในป๊อปอัป แล้วสั่ง chrome-use คลิกจริงตามพิกัด
DISMISS_WORDS = ['เข้าใจแล้ว', 'รับทราบ', 'ไว้ทีหลัง', 'ข้าม', 'ปิด', 'Got it', 'Skip', 'Later', 'Close', '知道了', '关闭']
DISMISS_TARGET = """(() => {const words=%s;
const inModal=e=>{for(let p=e;p;p=p.parentElement||(p.getRootNode&&p.getRootNode().host)){if(/^KS-MODAL/.test(p.tagName)||(p.getAttribute&&p.getAttribute('role')==='dialog'))return true;}return false;};
const b=Array.from(document.querySelectorAll('*')).find(e=>/^KS-BUTTON|^BUTTON$/.test(e.tagName)&&words.includes(e.textContent.trim())&&e.getClientRects().length&&inModal(e));
if(!b)return null;const r=b.getBoundingClientRect();return [Math.round(r.x+r.width/2),Math.round(r.y+r.height/2),b.textContent.trim()];})()""" % json.dumps(DISMISS_WORDS, ensure_ascii=False)


async def dismiss_modals(session):
    from dashboard_chrome import command, evaluate
    for _ in range(3):  # ป๊อปอัปซ้อนกันได้หลายชั้น
        try:
            target = await asyncio.to_thread(evaluate, DISMISS_TARGET, session)
            if not target:
                return
            await asyncio.to_thread(command, 'click', str(target[0]), str(target[1]), session=session)
            log(f'closed popup ({target[2]})')
            await asyncio.sleep(1.5)
        except Exception as exc:
            log(f'popup dismiss skipped: {exc}')
            return


async def select_period(session, picker, label):
    from dashboard_chrome import command, evaluate
    script = """(() => {const button=Array.from(document.querySelectorAll('button')).find(e=>e.textContent.trim()===%s && e.getClientRects().length);if(!button)return false;button.click();return true;})()""" % json.dumps(label)
    for _ in range(5):
        if await asyncio.to_thread(evaluate, script, session):
            return
        await dismiss_modals(session)
        await asyncio.to_thread(command, 'click', picker, session=session)
        await asyncio.sleep(1)
    raise RuntimeError('TikTok date picker did not become ready')


async def captured_response(session, name, tries=40):
    """รอ response ที่ดักไว้ (tries×3 วิ) · TikTok ตอบช้าได้ถึง 30 วิ · `wait` ของ chrome-use หมดที่ 25 วิ"""
    from dashboard_chrome import evaluate
    probe = '(() => window.__dashboardCapture?.[' + json.dumps(name) + '] || null)()'
    for _ in range(tries):
        found = await asyncio.to_thread(evaluate, probe, session)
        if found:
            return found
        await asyncio.sleep(3)
    raise RuntimeError('TikTok response not captured: ' + name)


async def fetch_compass_daily(days: int) -> dict:
    from dashboard_chrome import evaluate
    picker = '[data-tid="m4b_date_picker_range_picker"]'
    target, other = ('30 วันที่ผ่านมา', '7 วันที่ผ่านมา') if days > 7 else ('7 วันที่ผ่านมา', '30 วันที่ผ่านมา')

    async def pick(session, label, tries):
        await asyncio.to_thread(evaluate, 'window.__dashboardCapture = {}', session)
        await select_period(session, picker, label)
        return await captured_response(session, 'us_overview_day_trend', tries=tries)

    # เจอจริง 10 พ.ย. 69: หน้าเปิดมาเลือก "7 วันที่ผ่านมา" ไว้แล้ว กดซ้ำ = ไม่ยิงข้อมูล (เดิมกด 7 ก่อนเสมอ เลยค้างทุกรอบ)
    # → กดช่วงที่ต้องการก่อน ไม่ขยับค่อยสลับไปอีกช่วงแล้วกลับมา · หน้าเปิดใหม่ลองซ้ำ 3 รอบ
    last = None
    for attempt in range(3):
        try:
            session = await prepare_chrome(COMPASS_URL, picker)
            try:
                payload = await pick(session, target, 10)
            except RuntimeError:
                await pick(session, other, 20)
                payload = await pick(session, target, 20)
            return parse_compass(payload)
        except RuntimeError as exc:
            last = exc
            log(f'Compass attempt {attempt + 1}/3 failed: {exc}')
    raise last


async def fetch_daily_series(days: int) -> list:
    from dashboard_chrome import evaluate
    from dashboard_chrome import end_session
    # 22 พ.ย. 69: ท้าย testid (-rF7379) เป็นแฮชของ build TikTok เปลี่ยนได้ทุกครั้งที่ deploy → จับเฉพาะส่วนหน้า
    picker = '[data-testid^="dashboard-date-picker-index"]'
    # แท็บแยกจาก Compass — เจอจริง 10 พ.ย. 69 เปิดหน้าแอดต่อในแท็บเดิมแล้วแท็บหลุด ("session unavailable")
    session = 'tiktok-dashboard-ads'
    for attempt in range(2):
        try:
            await prepare_chrome(TARGET_URL, picker, session)
            try:
                await select_period(session, picker, 'เมื่อวาน')
                await captured_response(session, 'post_overview_stat', tries=10)
            except RuntimeError:  # ช่วงนั้นถูกเลือกค้างไว้แล้ว กดซ้ำไม่ยิง → สลับช่วง (วันที่ในแบบฟอร์มถูกแทนทีหลังอยู่แล้ว)
                await select_period(session, picker, '7 วันที่ผ่านมา')
                await captured_response(session, 'post_overview_stat', tries=20)
            break
        except RuntimeError:
            await asyncio.to_thread(end_session, session)
            if attempt:
                raise
    # เจอจริง 9–10 พ.ย. 69: TikTok ตอบช้าวันละ 5–30 วิ · 30 วันเรียงกัน ~2 นาที เกิน `wait` 25 วิ
    # และวันเดียวสะดุดก็ทิ้งค่าแอดทั้งชุด → ยิงพร้อมกัน 4 วัน · ซ้ำวันละ 3 ครั้ง · เก็บวันที่ได้ไว้
    script = """(async()=>{const template=window.__dashboardRequests.post_overview_stat;const dates=[];for(let i=0;i<%d;i++)dates.push(new Date(Date.now()+7*3600000-i*86400000).toISOString().slice(0,10));const rows=[];const failed=[];
async function one(date){for(let attempt=0;attempt<3;attempt++){try{const body=JSON.parse(template.body);body.start_time=date;body.end_time=date;const response=await fetch(template.url,{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});const payload=await response.json();if(payload.code===0&&payload.data?.statistics){rows.push({date,...payload.data.statistics});return;}}catch(e){}await new Promise(r=>setTimeout(r,2000*(attempt+1)));}failed.push(date);}
const queue=dates.slice();await Promise.all([0,1,2,3].map(async()=>{while(queue.length)await one(queue.shift());}));return {rows,failed};})()""" % min(days,30)
    launch = '(() => { window.__adsSyncJob = {done:false}; ' + script + '.then(r => window.__adsSyncJob = {done:true,...r}).catch(() => window.__adsSyncJob = {done:true,rows:[],failed:["all"]}); return true; })()'
    await asyncio.to_thread(evaluate, launch, session)
    job = {}
    for _ in range(60):  # รอได้ถึง ~5 นาที · ถามสั้น ๆ ทีละรอบ ไม่ใช้ wait 25 วิ (หมดเวลาแล้วไปเขี่ยสะพานทิ้ง)
        await asyncio.sleep(5)
        job = await asyncio.to_thread(evaluate, '(() => window.__adsSyncJob)()', session) or {}
        if job.get('done'):
            break
    if not job.get('done'):
        raise RuntimeError('TikTok ads still loading after 5 minutes')
    if job.get('failed'):
        log(f"Ads missing {len(job['failed'])} day(s): {', '.join(sorted(job['failed']))}")
    if not job.get('rows'):
        raise ValueError('TikTok ads response incomplete')
    return [{'date': row['date'], 'adSpend': float(row.get('cost') or 0), 'gmv': float(row.get('onsite_roi2_shopping_value') or 0), 'orders': int(row.get('onsite_roi2_shopping_sku') or 0)} for row in job['rows']]


async def sync_metrics(days):
    compass = await fetch_compass_daily(days)
    try:
        ads = {row['date']:row for row in await fetch_daily_series(days)}
    except Exception as exc:
        log(f'Ads unavailable ({type(exc).__name__}: {exc}); preserving existing ad spend')
        ads = {}
    rows = []
    for date, source in sorted(compass.items()):
        rows.append({'adsGmv': float(ads[date].get('gmv') or 0) if date in ads else None, 'date':date, 'gmv':source['gmv'], 'orders':int(source['orders']), 'adSpend':ads.get(date,{}).get('adSpend',0), 'impressions':int(source['prodImpUv']), 'clicks':int(source['prodClickUv'])})
    push('daily_metrics', rows, preserve=['adSpend'])
    complete = all(date in ads for date in compass)
    if complete:
        mark_synced()
    log(f'Synced {len(rows)} shop days and {len(ads)} ad days; latest={max(compass)}; complete={complete}')
    return complete


async def fetch_daily_series_playwright(days: int) -> list:
    """เปิดหน้าโฆษณา 1 ครั้งเพื่อดักแบบฟอร์มของ request แล้ว replay ทีละวันตรง ๆ

    เดิมวน page.goto() ใหม่ทุกวัน (30 วัน = โหลดหน้า 30 รอบ) ใช้เวลาเป็นสิบนาที
    และวันไหนหน้าโหลดไม่ทันก็หายไปเลย — เจอจริง 9 ส.ค. 2026 ค่าแอดหาย 5/30 วัน
    ตัว endpoint ไม่ได้เซ็นลายเซ็นที่ body (แก้ start_time/end_time แล้วยังผ่าน)
    จึง replay ผ่าน APIRequestContext ได้ เร็วกว่ามากและไม่มีปัญหาหน้าโหลดช้า
    """
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    now = datetime.datetime.now(BKK)

    # วันที่จะดึง: เมื่อวาน ย้อนหลังไป N วัน (ไม่รวมวันนี้)
    day_list = [
        (now - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(1, days + 1)
    ]

    captured = {}   # date_str -> statistics dict
    tpl = {}        # แบบฟอร์มของ request ที่ดักได้จากหน้าเว็บ

    async def on_request(req):
        if STAT_PATH in req.url and not tpl:
            tpl["url"] = req.url
            tpl["headers"] = await req.all_headers()
            tpl["body"] = req.post_data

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
        page.on("request", lambda r: asyncio.ensure_future(on_request(r)))

        try:
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(15000)
        except Exception as ex:
            log(f"  [debug] เปิดหน้าโฆษณาไม่ได้: {ex}")
        final_url = page.url

        if tpl:
            # header ขึ้นต้นด้วย ":" คือ pseudo-header ของ HTTP/2 ส่งซ้ำไม่ได้
            headers = {k: v for k, v in tpl["headers"].items()
                       if not k.startswith(":") and k.lower() not in ("content-length", "host")}
            for d in day_list:
                try:
                    body = json.loads(tpl["body"] or "{}")
                    body["start_time"] = d
                    body["end_time"] = d
                    resp = await ctx.request.post(tpl["url"], headers=headers, data=body, timeout=30000)
                    payload = await resp.json()
                    stats = (payload.get("data") or {}).get("statistics")
                    if payload.get("code") == 0 and stats:
                        captured[d] = stats
                except Exception as ex:
                    log(f"  [debug] ดึง {d} ไม่ได้: {str(ex)[:70]}")
                log(f"  {'✓' if d in captured else '✗'} {d}")

        await browser.close()

    if not captured:
        is_login = any(k in final_url.lower() for k in ("login", "account/login", "passport"))
        hint = ("⚠️ redirect ไป login — ต้อง login TikTok ใหม่ใน Chrome Profile 47" if is_login
                else ("ไม่พบ request post_overview_stat บนหน้า" if not tpl else "ยิง API แล้วไม่มีข้อมูลกลับมา"))
        raise Exception(f"TikTok: ไม่ได้รับข้อมูลเลย ({hint}) final={final_url[:120]}")

    rows = []
    for d, s in sorted(captured.items()):
        rows.append({
            "date": d,
            "gmv": float(s.get("onsite_roi2_shopping_value", 0) or 0),   # ⚠️ ads-attributed
            "orders": int(s.get("onsite_roi2_shopping_sku", 0) or 0),
            "adSpend": float(s.get("cost", 0) or 0),
            "roas": float(s.get("onsite_roi2_shopping", 0) or 0),
        })
    return rows


# ─── Compass: ยอดทั้งร้าน + ผู้เข้าชม รายวัน ─────────────────────────────────

def _mval(row: dict, mid: str) -> float:
    """ค่า metric อาจเป็นเลขตรงๆ หรือ JSON string {"value": ...}"""
    v = row.get(mid)
    if v is None:
        return 0.0
    try:
        j = json.loads(v)
        if isinstance(j, dict):
            v = j.get("value", 0)
    except (ValueError, TypeError):
        pass
    try:
        return float(v or 0)
    except (ValueError, TypeError):
        return 0.0


async def fetch_compass_daily_playwright(days: int) -> dict:
    """เปิดหน้า Compass → เลือก preset 7/30 วัน → ดัก us_overview_day_trend
    คืน dict: date_str -> {gmv, orders, customers, refunds, visitors, pageViews, prodImpUv, prodClickUv}"""
    from playwright.async_api import async_playwright

    preset = "30 วันที่ผ่านมา" if days > 7 else "7 วันที่ผ่านมา"
    if days > 30:
        log(f"  [compass] ⚠️ preset สูงสุด 30 วัน — วันที่เก่ากว่านั้นจะใช้ยอดจากแอด")

    pw_cookies = get_pw_cookies()
    captured = {}

    async def on_resp(resp):
        if "unified/query/us_overview_day_trend" not in resp.url:
            return
        try:
            body = json.loads(await resp.text())
            if body.get("code") != 0:
                return
            for d in body.get("data", []):
                for iv in d.get("intervals", []):
                    date_str = str(iv.get("start_date", ""))[:10]
                    rows = iv.get("rows") or []
                    if not date_str or not rows:
                        continue
                    row = rows[0].get("values", {})
                    captured[date_str] = {
                        k: _mval(row, mid) for k, mid in COMPASS_METRICS.items()
                    }
        except Exception:
            pass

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
        page.on("response", on_resp)
        await page.goto(COMPASS_URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(12000)

        # ปิด popup แนะนำฟีเจอร์ (ถ้ามี)
        for txt in ("Got it", "เข้าใจแล้ว", "รับทราบ"):
            try:
                await page.get_by_text(txt, exact=True).first.click(timeout=2000)
                await page.wait_for_timeout(500)
            except Exception:
                pass

        # เปิด date picker แล้วกด preset — browser ยิง day_trend พร้อมลายเซ็นเอง
        await page.locator('[data-tid="m4b_date_picker_range_picker"]').first.click(timeout=10000)
        await page.wait_for_timeout(1500)
        await page.get_by_text(preset, exact=True).first.click(timeout=6000)

        # รอจน day_trend มา (โพลสูงสุด 25 วิ)
        for _ in range(25):
            if captured:
                await page.wait_for_timeout(3000)  # เผื่อ interval ชุดท้ายตามมา
                break
            await page.wait_for_timeout(1000)
        await browser.close()

    if not captured:
        raise Exception("Compass: ไม่ได้ us_overview_day_trend (login หลุด? หน้าเปลี่ยน?)")
    return captured


# ─── Products: แคตตาล็อกสินค้า (รูป+ชื่อ+ยอดขายสะสม) ─────────────────────────
# จากหน้า /product/manage → POST growth/product_list (ติดแค่ Bsid ระดับ session
# ไม่มี X-Bogus → rewrite page_size ใน body ได้) ⚠️ ยอดวิวรายสินค้าอยู่หลัง
# compass/product-analysis ซึ่งมี CAPTCHA — ยังไม่ทำ ให้ dashboard จัดอันดับตามยอดขายไปก่อน

PRODUCTS_URL = "https://seller-th.tiktok.com/product/manage?shop_region=TH"


async def fetch_products() -> list:
    from playwright.async_api import async_playwright

    pw_cookies = get_pw_cookies()
    prods = {}

    # แก้ page_size เป็น 100 เพื่อดึงทีเดียวจบ (ไม่แก้จะได้แค่หน้าแรก 10 ตัว
    # และเลื่อนหน้าเท่าไหร่ก็ไม่โหลดเพิ่ม — ทดสอบแล้ว 9 ส.ค. 2026)
    async def route_handler(route):
        pd = route.request.post_data
        if pd:
            try:
                body = json.loads(pd)
                if "page_size" in body:
                    body["page_size"] = 100
                await route.continue_(post_data=json.dumps(body))
                return
            except Exception:
                pass
        await route.continue_()

    async def on_resp(resp):
        if "growth/product_list" not in resp.url:
            return
        try:
            body = json.loads(await resp.text())
            for p in body.get("data", {}).get("products", []):
                pid = str(p.get("product_id", ""))
                if not pid:
                    continue
                thumbs = (p.get("image") or {}).get("thumb_url_list") or []
                prods[pid] = {
                    "item_id": pid,
                    "name": p.get("product_title", ""),
                    "image_url": thumbs[0] if thumbs else None,
                    "orders": int(p.get("total_historical_orders", 0) or 0),
                    "soldTotal": int(p.get("total_historical_orders", 0) or 0),
                }
        except Exception:
            pass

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
        await page.route("**/growth/product_list*", route_handler)
        page.on("response", on_resp)
        await page.goto(PRODUCTS_URL, wait_until="domcontentloaded", timeout=60000)
        # ตารางสินค้าโหลดแบบ lazy — รอ 15 วิแล้วยิงเลยยังไม่ทันเสมอ (เจอ 9 ส.ค. 2026
        # ล้มเหลว 3 รอบติดทั้งที่ login ปกติ) ต้องรอนานกว่านั้นแล้วเลื่อนหน้ากระตุ้น
        await page.wait_for_timeout(25000)
        for _ in range(2):
            if prods:
                break
            await page.mouse.wheel(0, 2500)
            await page.wait_for_timeout(6000)
        await browser.close()

    if not prods:
        raise Exception("TikTok: growth/product_list ไม่มีข้อมูล (หน้าโหลดช้ากว่าที่รอ? login หลุด?)")
    return sorted(prods.values(), key=lambda x: x["orders"], reverse=True)


# ─── main ────────────────────────────────────────────────────────────────────

# launchd รัน 08:40 + รอบซ่อม 09:20/20:20 — รอบซ่อมข้ามถ้าวันนี้ดึงสำเร็จแล้ว
STATE_FILE = os.path.expanduser("~/Fahsai/automation/.sync-state/tiktok-dashboard-sync.last-success")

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
        log("วันนี้ดึงสำเร็จไปแล้ว — ข้ามรอบนี้ (ใส่ --force ถ้าต้องการรันซ้ำ)")
        return

    if 'metrics' in sys.argv:
        asyncio.run(sync_metrics(days))
        return

    log(f"=== TikTok dashboard sync: {days} วัน ===")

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
        compass, compass_err = try3("compass", lambda: asyncio.run(fetch_compass_daily(days)))

        if compass is None:
            raise Exception(f"ทั้ง ads และ compass ล้มเหลว: ads={ads_err} / compass={compass_err}")

        # merge ต่อวัน: ยอดทั้งร้านจาก Compass, ค่าแอดจาก Ads dashboard
        ads_by_date = {r["date"]: r for r in (ads_rows or [])}
        merged = {}
        for d in sorted(compass or {}):
            a = ads_by_date.get(d, {})
            c = (compass or {}).get(d)
            gmv = c["gmv"] if c else a.get("gmv", 0)
            orders = int(c["orders"] if c else a.get("orders", 0))
            ad_spend = a.get("adSpend", 0)
            imp = int(c["prodImpUv"]) if c else 0
            clk = int(c["prodClickUv"]) if c else 0
            merged[d] = {
                "date": d,
                "gmv": gmv,
                "orders": orders,
                "adSpend": ad_spend,
                "roas": (gmv / ad_spend) if ad_spend > 0 else 0,
                "impressions": imp,
                "clicks": clk,
                "ctr": (clk / imp * 100) if imp > 0 else 0,
                # ยอดขายจากแอด (GMV Max gross revenue) — ไม่มีข้อมูลแอดวันนั้น = None (เว็บคงค่าเดิม)
                "adsGmv": float(a.get("gmv", 0) or 0) if d in ads_by_date else None,
                "adsOrders": int(a.get("orders", 0) or 0) if d in ads_by_date else None,
            }
        rows = list(merged.values())

        log(f"ได้ข้อมูล {len(rows)} วัน (compass {len(compass or {})} / ads {len(ads_by_date)}) — กำลัง push...")
        # ฝั่งแอดให้มาไม่ครบทุกวัน (ดึงได้บ้างไม่ได้บ้าง) → ห้ามให้ 0 ทับค่าแอดเดิมของวันนั้น
        ads_partial = len(ads_by_date) < len(rows)
        if ads_partial:
            log(f"  ⚠️ ค่าแอดมาไม่ครบ ({len(ads_by_date)}/{len(rows)} วัน) — คงค่าเดิมของวันที่ขาดไว้")
        push("daily_metrics", rows, preserve=["adSpend"] if ads_partial else None)

        # แคตตาล็อกสินค้า (รูป+ยอดขายสะสม) — พังได้โดยไม่ล้ม sync (ข้อมูลเก่าใน DB คงอยู่)
        products, products_err = try3("products", lambda: asyncio.run(fetch_products()))
        if products:
            push("products", products)
            log(f"  สินค้า {len(products)} ตัว (top: {products[0]['name'][:40]} = {products[0]['orders']} orders)")
        total_gmv = sum(r["gmv"] for r in rows)
        total_spend = sum(r["adSpend"] for r in rows)
        total_visitors = sum(int(c["prodImpUv"]) for c in (compass or {}).values())
        src = "ทั้งร้าน (Compass)" if compass else "จากแอด (fallback)"
        log(f"เสร็จ ✓ GMV {src} ฿{total_gmv:,.2f} / spend ฿{total_spend:,.2f} / เห็นสินค้า {total_visitors:,} UV ({len(rows)} วัน)")

        if compass_err:
            send_telegram(f"⚠️ tiktok-dashboard-sync: Compass ล้มเหลว (ใช้ยอดแอดแทนรอบนี้):\n<code>{_html.escape(str(compass_err))[:1500]}</code>")
        if ads_err:
            send_telegram(f"⚠️ tiktok-dashboard-sync: Ads ล้มเหลว (adSpend=0 รอบนี้):\n<code>{_html.escape(str(ads_err))[:1500]}</code>")

        # mark เฉพาะตอนได้ครบทุกแหล่ง — ให้รอบซ่อม 09:20/20:20 ลองใหม่ถ้าแหล่งใดพัง
        if rows and not ads_err and not compass_err and not products_err:
            mark_synced()
    except Exception as e:
        log(f"ERROR: {e}")
        send_telegram(f"⚠️ tiktok-dashboard-sync error:\n<code>{_html.escape(str(e))[:1500]}</code>")
        sys.exit(1)


if __name__ == "__main__":
    main()
