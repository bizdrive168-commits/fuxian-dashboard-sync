#!/usr/bin/env python3
"""
facebook-dashboard-sync.py  v1
ยอดขาย Facebook (เพจใหม่) → แดชบอร์ด fuxian (platform='facebook')

แหล่งข้อมูล 2 ทาง:
1. ยอดขายรายวันจาก OMS เกณฑ์เดียวกับหน้าเป้ายอดขาย ตั้งแต่ 22 ต.ค. 2569 ตัดรายการยกเลิก
2. ค่าแอดรายวัน (เลือกทางแรกที่ใช้ได้):
   a) ทางการ: Graph API ด้วย access token (แบบเดียวกับ Ads MCP server ของ Meta)
      เก็บ token ไว้ที่ ~/.config/fb-ads-mcp/env  (FB_ADS_TOKEN=...)
      วิธีขอ token: developers.facebook.com/tools/explorer → สิทธิ์ ads_read
      → Access Token Debugger → กด Extend (ได้ 60 วัน) → วางลงไฟล์
   b) fallback เดิม: Ads Manager (act=1034044613446709) ผ่านโปรไฟล์บอท
      ~/.config/fb-bot-profile (บัญชี Pawitar FS) — Playwright ดัก token

Usage:
  python3 facebook-dashboard-sync.py           # อ่าน OMS + ดึงแอด + push
  python3 facebook-dashboard-sync.py --force   # ข้าม state วันนี้
"""
import asyncio, json, os, sys, time, datetime, urllib.request, urllib.parse
import html as _html  # error มี & < > ต้อง escape ไม่งั้น Telegram ตอบ 400 แล้วแจ้งเตือนหายเงียบ
from fb_sales_parser import parse_summary
from sync_security import load_sync_secret, facebook_snapshot_request
import pytz

DASHBOARD_URL = "https://fuxian-dashboard-delta.vercel.app/api/sync/push"
SYNC_SECRET = load_sync_secret()
LOG_FILE = os.path.expanduser("~/Fahsai/automation/facebook-dashboard-sync.log")
TG_ENV = os.path.expanduser("~/.config/fb-content/telegram-mkp.env")
BKK = pytz.timezone("Asia/Bangkok")
PLATFORM = "facebook"

# กลุ่ม Telegram ที่ทีมโพสต์สรุปยอด (จับ id ตอนดึงบอทเข้ากลุ่ม 2026-07-22)
SALES_GROUP_ID = -4174835021

STATE_DIR = os.path.expanduser("~/Fahsai/automation/.sync-state")
OFFSET_FILE = os.path.join(STATE_DIR, "fb-telegram-offset")
SALES_STORE = os.path.join(STATE_DIR, "fb-sales-daily.json")
# ข้อความในกลุ่มที่แกะไม่ได้ — เก็บดิบไว้ debug (getUpdates กิน update ไปแล้ว กู้จาก Telegram ไม่ได้)
UNPARSED_STORE = os.path.join(STATE_DIR, "fb-telegram-unparsed.json")
STALE_SALES_DAYS = 3   # ไม่มีสรุปยอดใหม่เกินกี่วันถึงจะเตือน
STATE_FILE = os.path.join(STATE_DIR, "facebook-dashboard-sync.last-success")

FB_PROFILE_DIR = os.path.expanduser("~/.config/fb-bot-profile")
FB_TOKEN_ENV = os.path.expanduser("~/.config/fb-ads-mcp/env")
AD_ACCOUNT_ID = "1034044613446709"   # Fuxian X 23Ads 1
BUSINESS_ID = "2317342445140696"

# field ค่าแอดใน daily (ที่เหลือคือ date/sales) — ใช้ตอน merge snapshot เดิม
AD_FIELDS = ("spend", "purchases", "adRevenue", "messaging", "impressions", "clicks",
             "reach", "linkClicks", "videoViews", "engagement", "landingViews",
             "addToCart", "checkout")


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


def send_telegram(text):
    try:  # กันแจ้งเตือน ⚠️/❌ เรื่องเดิมสแปมกลุ่มแจ้งปัญหา (alert_dedupe.py)
        import importlib.util as _ilu, os as _os
        _sp = _ilu.spec_from_file_location("alert_dedupe", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "alert_dedupe.py"))
        _ad = _ilu.module_from_spec(_sp); _sp.loader.exec_module(_ad)
        if _ad.suppress(text, __file__):
            log("  telegram: ข้ามแจ้งเตือนซ้ำ (เตือนเรื่องนี้ไปแล้วภายใน %d นาที)" % _ad.WINDOW_MIN)
            return
    except Exception:
        pass
    if "--quiet" in sys.argv:
        return
    try:
        creds = load_env(TG_ENV)
        data = json.dumps({"chat_id": creds["TELEGRAM_CHAT_ID"], "text": text, "parse_mode": "HTML"}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{creds['TELEGRAM_BOT_TOKEN']}/sendMessage",
            data=data, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20)
    except Exception as e:
        log(f"  telegram failed: {e}")


def push(type_, data, preserve=None):
    """preserve: ชื่อฟิลด์ที่ห้ามให้ค่า 0 ของรอบนี้ทับของเดิม (ดู /api/sync/push)"""
    if not SYNC_SECRET:
        raise RuntimeError("SYNC_SECRET must be configured in the environment or macOS Keychain")
    payload = {"type": type_, "data": data, "platform": PLATFORM}
    if preserve:
        payload["preserve"] = preserve
    body = json.dumps(payload).encode()
    req = urllib.request.Request(DASHBOARD_URL, data=body, headers={
        "Content-Type": "application/json", "x-sync-secret": SYNC_SECRET})
    resp = json.loads(urllib.request.urlopen(req, timeout=30).read())
    log(f"  → dashboard [{type_}] platform={PLATFORM}: saved={resp.get('saved', 0)}")
    return resp


# ─── 1) อ่านสรุปยอดจากกลุ่ม Telegram ─────────────────────────────────────────

def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def read_telegram_sales() -> dict:
    """ดึงข้อความใหม่จากกลุ่ม → parse → merge ลง store สะสม แล้วคืน store ทั้งก้อน
    store: {"YYYY-MM-DD": {"facebook": 43320.0, "total": ..., "cumulative": ...}}"""
    creds = load_env(TG_ENV)
    token = creds["TELEGRAM_BOT_TOKEN"]
    offset = int((_load_json(OFFSET_FILE, 0) or 0))
    store = _load_json(SALES_STORE, {})

    new_msgs = 0
    unparsed: list = []
    try:
      while True:
        url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&offset={offset + 1}&limit=100"
        d = json.loads(urllib.request.urlopen(url, timeout=15).read())
        updates = d.get("result", [])
        if not updates:
            break
        for u in updates:
            offset = max(offset, u["update_id"])
            # รับทั้งข้อความใหม่และข้อความที่ถูกแก้ไข (ทีมอาจแก้เลขย้อนหลัง)
            msg = u.get("message") or u.get("edited_message") or {}
            chat = msg.get("chat", {})
            if chat.get("id") != SALES_GROUP_ID:
                # กลุ่มธรรมดาอาจถูกอัพเกรดเป็น supergroup — ตามไปอ่าน id ใหม่
                if msg.get("migrate_from_chat_id") == SALES_GROUP_ID:
                    log(f"  ⚠️ กลุ่มย้ายเป็น supergroup id ใหม่ = {chat.get('id')} — แก้ SALES_GROUP_ID ในไฟล์นี้")
                continue
            # ทีมโพสต์เป็นรูป+แคปชั่นก็ได้ — ข้อความจะอยู่ใน caption ไม่ใช่ text
            body = msg.get("text") or msg.get("caption") or ""
            parsed = parse_summary(body)
            if not parsed and body.strip():
                # getUpdates กิน update ไปแล้ว ถ้าแกะไม่ได้แล้วปล่อยผ่าน = ยอดวันนั้นหายถาวร
                # เก็บดิบไว้ให้ไล่ดูว่าทีมเปลี่ยนรูปแบบข้อความตรงไหน แล้ว backfill ได้
                unparsed.append({"date": msg.get("date"), "text": body[:500]})
            if parsed:
                slot = store.get(parsed["date"], {})
                slot.update({
                    "facebook": parsed["channels"].get("facebook", slot.get("facebook", 0.0)),
                    "total": parsed.get("total"),
                    "cumulative": parsed.get("cumulative"),
                })
                store[parsed["date"]] = slot
                new_msgs += 1
                log(f"  ✓ สรุปยอด {parsed['date']}: FB ฿{slot['facebook']:,.2f}")
        if len(updates) < 100:
            break
    except Exception as e:
        # Telegram ล่ม/ช้า ไม่ควรทำให้ยอดที่ backfill ไว้แล้ว push ไม่ได้ — ใช้ store เดิม
        log(f"  ⚠️ อ่าน Telegram ไม่ได้ (ใช้ยอดที่เก็บไว้เดิม): {e}")

    _save_json(OFFSET_FILE, offset)
    _save_json(SALES_STORE, store)
    log(f"  Telegram: ข้อความสรุปใหม่ {new_msgs} / สะสม {len(store)} วัน")

    if unparsed:
        old = _load_json(UNPARSED_STORE, [])
        _save_json(UNPARSED_STORE, (old + unparsed)[-200:])
        log(f"  ⚠️ มีข้อความในกลุ่มที่แกะไม่ได้ {len(unparsed)} ข้อความ — ดูที่ {UNPARSED_STORE}")
        send_telegram(f"⚠️ facebook-dashboard-sync: แกะข้อความสรุปยอดไม่ได้ {len(unparsed)} ข้อความ "
                      f"(รูปแบบเปลี่ยน?)\n<code>{(unparsed[0].get('text') or '')[:300]}</code>")

    # ยอดขายจริงหายไปนานโดยไม่มีใครรู้ = ตัดสินใจเรื่องงบแอดจากตัวเลขที่ไม่มีอยู่
    newest = max(store.keys(), default=None)
    if newest:
        gap = (datetime.date.today() - datetime.date.fromisoformat(newest)).days
        if gap > STALE_SALES_DAYS:
            log(f"  ⚠️ ไม่มีสรุปยอดใหม่มา {gap} วันแล้ว (ล่าสุด {newest})")
            send_telegram(f"⚠️ ยอดขาย Facebook ไม่ได้อัปเดตมา <b>{gap} วัน</b> (ล่าสุด {newest})\n"
                          f"แดชบอร์ดจะคิดกำไร FB ไม่ได้จนกว่าจะมีสรุปยอดใหม่ในกลุ่ม")

    return store


# ─── 2) ค่าแอดจาก Ads Manager (โปรไฟล์บอท) ──────────────────────────────────
# เปิดหน้า Ads Manager → ดัก access token ที่หน้าใช้เรียก adsmanager-graph เอง
# → เรียก /act_X/insights?time_increment=1 ผ่าน ctx.request (cookie ต้องติดไปด้วย
#   ไม่งั้น token decrypt ไม่ผ่าน) ได้ spend/impressions/clicks/purchases รายวัน

def _act_val(items, key, *action_types):
    """หา value จาก actions/action_values ตาม action_type (ลองหลายชื่อ เอาตัวแรกที่เจอ)"""
    for t in action_types:
        for a in (items or []):
            if a.get("action_type") == t:
                try:
                    return float(a.get(key, a.get("value", 0)) or 0)
                except (ValueError, TypeError):
                    return 0.0
    return 0.0


def _pack_row(row, sparse=False):
    """sparse=True: ตัด field ค่า 0 ทิ้ง (ใช้กับแถว breakdown ที่เยอะมาก — หน้าเว็บ ?? 0 เอง)"""
    acts, vals = row.get("actions", []), row.get("action_values", [])
    d = {
        "spend": round(float(row.get("spend", 0) or 0), 2),
        "impressions": int(row.get("impressions", 0) or 0),
        "clicks": int(row.get("clicks", 0) or 0),
        "reach": int(row.get("reach", 0) or 0),
        "linkClicks": int(row.get("inline_link_clicks", 0) or 0),
        "purchases": int(_act_val(acts, "value", "omni_purchase")),
        "adRevenue": round(_act_val(vals, "value", "omni_purchase"), 2),
        "messaging": int(_act_val(acts, "value", "onsite_conversion.total_messaging_connection")),
        "videoViews": int(_act_val(acts, "value", "video_view")),
        "engagement": int(_act_val(acts, "value", "post_engagement")),
        "landingViews": int(_act_val(acts, "value", "landing_page_view")),
        "addToCart": int(_act_val(acts, "value", "omni_add_to_cart", "add_to_cart")),
        "checkout": int(_act_val(acts, "value", "omni_initiated_checkout", "initiate_checkout")),
    }
    if sparse:
        return {k: v for k, v in d.items() if v}
    return d


def _spent(rows):
    """ตัดแถว spend=0 ทิ้ง (breakdown คูณวัน แถวศูนย์เยอะมาก — ลดขนาด snapshot)"""
    return [r for r in rows if float(r.get("spend", 0) or 0) > 0]


def _top_by_spend(rows, key_fn, top_n):
    """เก็บเฉพาะกลุ่ม (เช่น ad/region) ที่ใช้เงินสูงสุด top_n กลุ่ม กัน snapshot บวม"""
    totals = {}
    for r in rows:
        k = key_fn(r)
        totals[k] = totals.get(k, 0) + float(r.get("spend", 0) or 0)
    keep = set(sorted(totals, key=lambda k: -totals[k])[:top_n])
    return [r for r in rows if key_fn(r) in keep]


def _rows_to_result(res) -> dict:
    """res: dict จาก _insights_queries → snapshot พร้อมส่งขึ้นแดชบอร์ด
    ทุกก้อนเป็น "รายวัน" ให้หน้าเว็บกรองช่วงวันที่เอง (ยกเว้น hourly = รวม 30 วันล่าสุด)"""
    # ก้อน ad ถูกยิงแยกเป็นช่วงๆ (ad#0, ad#1, ...) — รวมกลับเป็น "ad" ก้อนเดียว
    res = dict(res)
    chunks = sorted(k for k in res if k.startswith("ad#"))
    if chunks:
        res["ad"] = [r for k in chunks for r in res.pop(k)]
    daily = {r["date_start"]: _pack_row(r) for r in res.get("account", [])}
    campaign_daily = [{
        "date": r["date_start"],
        "name": r.get("campaign_name", ""),
        "objective": r.get("objective", ""),
        **_pack_row(r),
    } for r in res.get("campaign", [])]
    adset_daily = [{
        "date": r["date_start"],
        "campaign": r.get("campaign_name", ""),
        "name": r.get("adset_name", ""),
        **_pack_row(r, sparse=True),
    } for r in _spent(res.get("adset", []))]
    ad_daily = [{
        "date": r["date_start"],
        "campaign": r.get("campaign_name", ""),
        "adset": r.get("adset_name", ""),
        "name": r.get("ad_name", ""),
        **_pack_row(r, sparse=True),
    } for r in _top_by_spend(_spent(res.get("ad", [])), lambda r: r.get("ad_name", ""), 30)]
    demo_daily = [{
        "date": r["date_start"],
        "age": r.get("age", ""),
        "gender": r.get("gender", ""),
        **_pack_row(r, sparse=True),
    } for r in _spent(res.get("demo", []))]
    platform_daily = [{
        "date": r["date_start"],
        "platform": r.get("publisher_platform", ""),
        "position": r.get("platform_position", ""),
        **_pack_row(r, sparse=True),
    } for r in _spent(res.get("platform", []))]
    region_daily = [{
        "date": r["date_start"],
        "region": r.get("region", ""),
        **_pack_row(r, sparse=True),
    } for r in _top_by_spend(_spent(res.get("region", [])), lambda r: r.get("region", ""), 15)]
    hourly = [{
        "hour": r.get("hourly_stats_aggregated_by_advertiser_time_zone", ""),
        **_pack_row(r),
    } for r in res.get("hourly", [])]
    # รูป creative: map ชื่อ ad → thumbnail (เก็บเฉพาะ ad ที่ติด top ใน adDaily กัน snapshot บวม)
    ad_names = {r["name"] for r in ad_daily}
    ad_thumbs = {}
    for a in res.get("ads_meta", []):
        cr = a.get("creative") or {}
        url = cr.get("thumbnail_url") or cr.get("image_url")
        if url and a.get("name") in ad_names and a.get("name") not in ad_thumbs:
            ad_thumbs[a["name"]] = url
    # meta เฉพาะแคมเปญที่ยัง ACTIVE หรือมีผลในช่วงที่ดึง (บัญชีมีแคมเปญเก่าหลายร้อยตัว)
    active_names = {r.get("campaign_name", "") for r in res.get("campaign", [])}
    campaign_meta = [{
        "name": c.get("name", ""),
        "status": c.get("effective_status", ""),
        "objective": c.get("objective", ""),
        "dailyBudget": (int(c["daily_budget"]) / 100) if c.get("daily_budget") else None,
        "lifetimeBudget": (int(c["lifetime_budget"]) / 100) if c.get("lifetime_budget") else None,
        "startTime": c.get("start_time"),
    } for c in res.get("campaigns_meta", [])
        if c.get("effective_status") == "ACTIVE" or c.get("name", "") in active_names]
    return {
        "daily": daily, "campaignDaily": campaign_daily,
        "adsetDaily": adset_daily, "adDaily": ad_daily,
        "demoDaily": demo_daily, "platformDaily": platform_daily,
        "regionDaily": region_daily, "hourly": hourly,
        "campaignMeta": campaign_meta, "adThumbs": ad_thumbs,
    }


def _time_range(days: int) -> str:
    now = datetime.datetime.now(BKK)
    since = (now - datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    return json.dumps({"since": since, "until": now.strftime("%Y-%m-%d")})


AD_CHUNK_DAYS = 15


def _chunk_ranges(days: int, size: int = AD_CHUNK_DAYS) -> list:
    """แบ่งช่วง days วันล่าสุดเป็นก้อนละ size วัน (ไม่ทับกัน) — เก่าสุดก่อน"""
    today = datetime.datetime.now(BKK).date()
    start = today - datetime.timedelta(days=days)
    out = []
    while start <= today:
        end = min(start + datetime.timedelta(days=size - 1), today)
        out.append(json.dumps({"since": start.strftime("%Y-%m-%d"), "until": end.strftime("%Y-%m-%d")}))
        start = end + datetime.timedelta(days=1)
    return out


BASE_FIELDS = "spend,impressions,clicks,reach,inline_link_clicks,actions,action_values"


def _insights_queries(days: int) -> dict:
    """ทุก query ที่ต้องยิงต่อรอบ: {key: (endpoint, params)} — endpoint 'insights' หรือ 'campaigns'"""
    tr = _time_range(days)
    daily = {"time_range": tr, "time_increment": "1", "limit": "500"}
    # ระดับ ad × 90 วันในคำขอเดียวหนักเกิน → FB ตอบ code 2 / subcode 1504044
    # "Service temporarily unavailable" ทุกรอบ (17 พ.ย. 69 ตาราง ad เหลือ 0 หรือได้แค่บางช่วง)
    # → ยิงทีละ 15 วัน ก้อนไหนพังเสียแค่ก้อนนั้น
    ad_chunks = {
        f"ad#{i}": ("insights", {"time_range": r, "time_increment": "1", "limit": "200", "level": "ad",
                                 "fields": "campaign_name,adset_name,ad_name," + BASE_FIELDS})
        for i, r in enumerate(_chunk_ranges(days))
    }
    return {
        "account": ("insights", {**daily, "fields": BASE_FIELDS}),
        "campaign": ("insights", {**daily, "level": "campaign",
                                  "fields": "campaign_name,objective," + BASE_FIELDS}),
        "adset": ("insights", {**daily, "level": "adset",
                               "fields": "campaign_name,adset_name," + BASE_FIELDS}),
        **ad_chunks,
        "demo": ("insights", {**daily, "fields": BASE_FIELDS, "breakdowns": "age,gender"}),
        "platform": ("insights", {**daily, "fields": BASE_FIELDS,
                                  "breakdowns": "publisher_platform,platform_position"}),
        "region": ("insights", {**daily, "fields": BASE_FIELDS, "breakdowns": "region"}),
        # รายชั่วโมง: รวมทั้งช่วง 30 วันล่าสุด (ไม่แยกวัน — เอาไว้ดูว่าช่วงเวลาไหนเวิร์ค)
        "hourly": ("insights", {"time_range": _time_range(30), "limit": "200",
                                "fields": BASE_FIELDS,
                                "breakdowns": "hourly_stats_aggregated_by_advertiser_time_zone"}),
        # สถานะ + งบของแคมเปญ (คนละ endpoint กับ insights)
        "campaigns_meta": ("campaigns", {"fields": "name,objective,effective_status,daily_budget,lifetime_budget,start_time",
                                         "limit": "200"}),
        # รูป creative ของตัวโฆษณา (thumbnail 256px — URL มีวันหมดอายุ แต่ sync รายวันรีเฟรชให้เอง)
        "ads_meta": ("ads", {"fields": "name,creative.thumbnail_width(256).thumbnail_height(256){thumbnail_url,image_url}",
                             "limit": "500"}),
    }


# ── ทางการ: Graph API ด้วย access token (ไม่ต้องเปิดเบราว์เซอร์) ──────────────

def load_fb_token():
    try:
        return load_env(FB_TOKEN_ENV).get("FB_ADS_TOKEN") or None
    except OSError:
        return None


def fetch_ads_token(days: int, token: str) -> dict:
    """ดึง insights จาก graph.facebook.com ตรงๆ ด้วย token ทางการ
    (สิทธิ์ ads_read — แบบเดียวกับที่ Ads MCP server ของ Meta ใช้เบื้องหลัง)"""
    def graph_all(endpoint, params):
        rows = []
        url = (f"https://graph.facebook.com/v23.0/act_{AD_ACCOUNT_ID}/{endpoint}"
               f"?{urllib.parse.urlencode({**params, 'access_token': token})}")
        for _ in range(60):  # กันวนไม่จบ
            body = json.loads(urllib.request.urlopen(url, timeout=60).read())
            rows.extend(body.get("data", []))
            url = (body.get("paging") or {}).get("next")
            if not url:
                break
        return rows

    res = {}
    for key, (endpoint, params) in _insights_queries(days).items():
        try:
            res[key] = graph_all(endpoint, params)
        except Exception as e:
            if key in ("account", "campaign"):
                raise  # ก้อนหลักพังต้องรู้ — ก้อนเสริม (breakdown) พังแค่ข้าม
            log(f"  ⚠️ ดึง {key} ไม่ได้ (ข้าม): {e}")
            res[key] = []
    return _rows_to_result(res)


async def fetch_ads(days: int = 30) -> dict:
    """ดึงจากกระดานแอด 2 ระดับ: รายวัน (daily) + รายแคมเปญ (campaigns)
    คืน {"daily": {date: {...}}, "campaigns": [{...}], "totals": {...}}"""
    from playwright.async_api import async_playwright
    from urllib.parse import parse_qs, urlparse

    am_url = (f"https://adsmanager.facebook.com/adsmanager/manage/campaigns"
              f"?act={AD_ACCOUNT_ID}&business_id={BUSINESS_ID}&global_scope_id={BUSINESS_ID}")

    token = {"v": None}

    def on_request(req):
        if "adsmanager-graph.facebook.com" in req.url and token["v"] is None:
            t = (parse_qs(urlparse(req.url).query).get("access_token") or [None])[0]
            if t and len(t) > 100:
                token["v"] = t

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            FB_PROFILE_DIR, headless=True,
            viewport={"width": 1440, "height": 900},
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        page.on("request", on_request)
        await page.goto(am_url, wait_until="domcontentloaded", timeout=90000)
        for _ in range(40):
            if token["v"]:
                break
            await page.wait_for_timeout(1000)

        if not token["v"]:
            final = page.url
            await ctx.close()
            is_login = "login" in final.lower()
            hint = "session หลุด — รัน fb-bot-login.py แล้วล็อกอินใหม่" if is_login else "ไม่เห็น request adsmanager-graph"
            raise Exception(f"FB Ads: ไม่ได้ access token ({hint})")

        async def graph_all(endpoint, params):
            """ดึงทุกหน้า (insights paginate ทีละ ~limit rows)"""
            rows = []
            url = (f"https://adsmanager-graph.facebook.com/v22.0/act_{AD_ACCOUNT_ID}/{endpoint}"
                   f"?{urllib.parse.urlencode(params)}")
            for _ in range(60):  # กันวนไม่จบ
                # FB ตัดสายกลางคัน (read ECONNRESET / socket hang up) เป็นประจำเวลาขอ
                # ช่วง 90 วันแบบรายวัน — ยิงครั้งเดียวแล้วยอมแพ้ = ค่าแอดหายทั้งวัน
                # (16-17 ก.ย. 69 แดชบอร์ดขึ้น ฿0 ทุกวันเพราะเหตุนี้) → ลองซ้ำก่อนยอมแพ้
                resp = None
                for attempt in range(3):
                    try:
                        resp = await ctx.request.get(
                            url, headers={"Referer": "https://adsmanager.facebook.com/"},
                            timeout=60000)
                        break
                    except Exception as e:  # noqa: BLE001 — playwright โยน error ของตัวเอง
                        transient = any(w in str(e).lower() for w in
                                        ("econnreset", "socket hang up", "timeout",
                                         "econnaborted", "network"))
                        if attempt == 2 or not transient:
                            raise
                        log(f"  ↻ {endpoint} สะดุด ({str(e)[:60]}) — ลองใหม่ใน {5 * (attempt + 1)}s")
                        await asyncio.sleep(5 * (attempt + 1))
                body = json.loads(await resp.text())
                if "data" not in body:
                    if not rows:
                        raise Exception(f"FB Ads: {json.dumps(body.get('error', body))[:200]}")
                    break
                rows.extend(body["data"])
                nxt = (body.get("paging") or {}).get("next")
                if not nxt:
                    break
                url = nxt
            return rows

        # ยิงครบทุก query (บัญชี/แคมเปญ/adset/ad/breakdown ต่างๆ) — หน้าเว็บ filter วันที่เอง
        res = {}
        for key, (endpoint, params) in _insights_queries(days).items():
            try:
                res[key] = await graph_all(endpoint, {**params, "access_token": token["v"]})
            except Exception as e:
                if key in ("account", "campaign"):
                    raise
                log(f"  ⚠️ ดึง {key} ไม่ได้ (ข้าม): {e}")
                res[key] = []
        await ctx.close()

    return _rows_to_result(res)


def fetch_prev_snapshot() -> dict:
    """snapshot ก้อนก่อนหน้าที่อยู่บนแดชบอร์ด (ไม่มี/อ่านไม่ได้ = {})"""
    try:
        with urllib.request.urlopen(facebook_snapshot_request(DASHBOARD_URL.split('/api/')[0]), timeout=30) as r:
            return (json.loads(r.read()) or {}).get("snapshot") or {}
    except Exception as e:
        log(f"  ⚠️ อ่าน snapshot เดิมไม่ได้: {e}")
        return {}


def keep_prev_ads(snapshot: dict, sales_by_date: dict) -> dict:
    """ค่าแอดรอบนี้ดึงไม่ได้ → ยืมตัวเลขแอดจาก snapshot เดิมมาใส่แทน
    (/api/sync/push ลบ snapshot เก่าทิ้งทุกครั้งที่ push — ปล่อยก้อนเปล่าขึ้นไป
     หน้า Facebook บนแดชบอร์ดว่างทั้งหน้าทันที เจอจริง 2026-09-16)
    ยอดขายยังเป็นของรอบนี้ และ adsError ยังติดไปให้หน้าเว็บขึ้นแถบเตือน"""
    prev = fetch_prev_snapshot()
    prev_daily = {r["date"]: r for r in (prev.get("daily") or []) if r.get("date")}
    if not any(any(r.get(f) for f in AD_FIELDS) for r in prev_daily.values()):
        # ยืมไม่ได้ (อ่านของเดิมไม่ออก/ของเดิมก็ว่าง) → **ห้าม push ก้อนเปล่าทับ**
        # 20 ก.ย. 69 รอบที่ Playwright เปิดเบราว์เซอร์ไม่ได้ ดันก้อนไม่มีค่าแอดขึ้นไป
        # ลบค่าแอด 91 วันหายทั้งแดชบอร์ด (ของดีถูกทับตอน 20:43 หลังรอบ 20:33 สำเร็จ)
        return None

    daily = {r["date"]: r for r in snapshot["daily"]}
    for d, old in prev_daily.items():
        row = daily.setdefault(d, {"date": d, "sales": sales_by_date.get(d, 0.0)})
        for f in AD_FIELDS:
            row[f] = old.get(f, 0) or 0
    snapshot["daily"] = [daily[d] for d in sorted(daily)]
    for key in ("campaignDaily", "adsetDaily", "adDaily", "demoDaily", "platformDaily",
                "regionDaily", "hourly", "campaignMeta", "adThumbs"):
        if prev.get(key):
            snapshot[key] = prev[key]
    snapshot["adsStale"] = True
    snapshot["adsFreshUntil"] = max((d for d, r in prev_daily.items() if r.get("spend")), default=None)
    log(f"  ↩︎ ใช้ค่าแอดจาก snapshot เดิมแทน (ค่าแอดล่าสุดถึง {snapshot['adsFreshUntil']})")
    return snapshot


# ─── main ────────────────────────────────────────────────────────────────────

def synced_today():
    try:
        with open(STATE_FILE) as f:
            return f.read().strip() == str(datetime.datetime.now(BKK).date())
    except OSError:
        return False


def mark_synced():
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        f.write(str(datetime.datetime.now(BKK).date()))


def read_oms_sales():
    # Same cutover and exclusions as fuxian/lib/targets/store.ts.
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fuxian-orders", "collectors"))
    from common import db
    today = datetime.datetime.now(BKK).date()
    start = max(datetime.date(2026, 10, 22), today - datetime.timedelta(days=90))
    with db() as conn:
        rows = conn.execute("""SELECT day, sum(total), sum(orders)
            FROM commerce.dashboard_oms_daily_sales
            WHERE tenant='fuxian' AND platform='facebook' AND status <> 'cancelled'
            AND day BETWEEN %s AND %s GROUP BY day""", (start, today)).fetchall()
    if not rows or max(r[0] for r in rows) < today - datetime.timedelta(days=3):
        raise RuntimeError("Missing or stale Facebook OMS data")
    store = {str(start + datetime.timedelta(days=i)): {"facebook": 0.0, "orders": 0}
             for i in range((today-start).days+1)}
    for day, total, orders in rows:
        store[str(day)] = {"facebook": round(float(total), 2), "orders": int(orders)}
    # Historical Daily Ads real sales before OMS cutover. Never overlap the live source.
    history = os.path.join(os.path.dirname(os.path.abspath(__file__)), "facebook-sales-history.json")
    with open(history, encoding="utf8") as f:
        for day, values in json.load(f)["rows"].items():
            if today - datetime.timedelta(days=90) <= datetime.date.fromisoformat(day) < datetime.date(2026,10,22):
                store[day] = values
    return store


def metrics(store, adaily, ads_err):
    rows = []
    for d in sorted(set(store) & set(adaily)):
        gmv = float(store.get(d, {}).get("facebook", 0) or 0)
        a = adaily.get(d, {})
        spend = float(a.get("spend", 0) or 0)
        rows.append({
            "date": d, "gmv": gmv,
            "orders": store[d]["orders"], "adsOrders": int(a.get("purchases", 0) or 0),
            "adSpend": spend,
            "roas": (gmv / spend) if spend > 0 else 0,
            "impressions": int(a.get("impressions", 0) or 0),
            "clicks": int(a.get("clicks", 0) or 0),
            # ยอดขายจากแอด = มูลค่าการซื้อที่ Meta นับ (purchase value) — ดึงแอดไม่ได้ = None (เว็บคงค่าเดิม)
            "adsGmv": None if ads_err else round(float(a.get("adRevenue", 0) or 0), 2),
        })
    return rows


def main():
    if synced_today() and "--force" not in sys.argv:
        log("วันนี้ดึงสำเร็จไปแล้ว — ข้ามรอบนี้ (ใส่ --force ถ้าต้องการรันซ้ำ)")
        return

    log("=== Facebook dashboard sync ===")
    try:
        store = read_oms_sales()
        if "--sales-only" in sys.argv:
            snapshot = fetch_prev_snapshot()
            if not snapshot.get("daily") or not snapshot.get("campaignDaily") or snapshot.get("adsError"):
                raise RuntimeError("No healthy Facebook ad snapshot")
            daily = {r["date"]: r for r in snapshot["daily"]}
            if not set(store).issubset(daily):
                raise RuntimeError("Sales dates outside existing ad snapshot")
            rows = metrics(store, daily, False)
            for d, v in store.items():
                daily[d]["sales"] = v["facebook"]
            snapshot.update(salesDays=sorted(store), fbTotalAllTime=round(sum(v["facebook"] for v in store.values()), 2))
            if push("daily_metrics", rows).get("saved") != len(rows):
                raise RuntimeError("Incomplete Facebook metrics")
            push("fb_ads", snapshot)
            live = fetch_prev_snapshot()
            if live.get("daily") != snapshot["daily"] or live.get("campaignDaily") != snapshot["campaignDaily"]:
                raise RuntimeError("Facebook snapshot mismatch")
            log(f"Verified Facebook Daily Ads + OMS {len(rows)} days, {snapshot['fbTotalAllTime']}")
            return

        ads = {"daily": {}, "campaignDaily": []}
        ads_err = None
        try:
            token = load_fb_token()
            if token:
                try:
                    ads = fetch_ads_token(90, token)
                    log("  ค่าแอดผ่าน Graph API (token ทางการ)")
                except Exception as e:
                    log(f"  ⚠️ token ทางการใช้ไม่ได้ ({e}) — fallback เปิด Ads Manager")
                    send_telegram("⚠️ facebook-dashboard-sync: token ทางการใช้ไม่ได้ "
                                  f"(อาจหมดอายุ — ต่ออายุที่ Graph API Explorer):\n<code>{_html.escape(str(e))[:1500]}</code>")
                    ads = asyncio.run(fetch_ads(days=90))
            else:
                ads = asyncio.run(fetch_ads(days=90))
            n_camp = len({c["name"] for c in ads["campaignDaily"]})
            log(f"  Ads Manager: {len(ads['daily'])} วัน / {n_camp} แคมเปญ / {len(ads['campaignDaily'])} แถวรายวัน")
        except Exception as e:
            ads_err = e
            log(f"  ค่าแอดดึงไม่ได้รอบนี้: {e}")
            send_telegram(f"⚠️ facebook-dashboard-sync: ค่าแอดดึงไม่ได้:\n<code>{_html.escape(str(e))[:1500]}</code>")

        adaily = ads["daily"]

        # 1) daily_metrics — ให้ตัวเลข KPI ในหน้ารวมทำงาน (gmv=ยอดขายจริงจาก OMS, ad=จากกระดาน)
        if ads_err:
            # Reuse verified ad rows for sales updates without clearing existing ad metrics.
            previous = fetch_prev_snapshot()
            adaily = {r["date"]: r for r in previous.get("daily", [])}
        rows = metrics(store, adaily, False)
        if not rows:
            raise RuntimeError("No overlapping sales and ad dates")
        # ค่าแอดดึงไม่ได้ = อย่าให้ adSpend=0 ทับค่าแอดเดิมของวันเก่า (ยอดขายยังอัปเดตได้)
        if push("daily_metrics", rows, preserve=["adSpend"] if ads_err else None).get("saved") != len(rows):
            raise RuntimeError("Incomplete Facebook metrics")

        # 2) fb_ads snapshot — เก็บ "รายวัน" ทั้งหมด ให้หน้าเว็บกรองช่วงวันที่เองได้
        sales_by_date = {d: float(v.get("facebook", 0) or 0) for d, v in store.items()}
        latest_cumulative = next(
            (v.get("cumulative") for d, v in sorted(store.items(), reverse=True) if v.get("cumulative")), None)

        # daily รวม (ค่าแอด + ยอดขายจาก OMS ต่อวัน) — เอาทุก field ที่ _pack_row ให้มา
        merged_daily = []
        for d in sorted(set(adaily) | set(store)):
            a = adaily.get(d, {})
            merged_daily.append({
                "date": d,
                **{k: a.get(k, 0) for k in AD_FIELDS},
                "sales": sales_by_date.get(d, 0.0),
            })

        snapshot = {
            "adAccount": {"id": AD_ACCOUNT_ID, "name": "Fuxian X 23Ads 1"},
            "daily": merged_daily,               # รายวัน (ค่าแอด + ยอดขาย OMS)
            "campaignDaily": ads["campaignDaily"],  # รายวัน×แคมเปญ (ให้หน้าเว็บ group เอง)
            "adsetDaily": ads.get("adsetDaily", []),      # รายวัน×ชุดโฆษณา
            "adDaily": ads.get("adDaily", []),            # รายวัน×ตัวโฆษณา (top 60 ตามงบ)
            "demoDaily": ads.get("demoDaily", []),        # รายวัน×อายุ×เพศ
            "platformDaily": ads.get("platformDaily", []),  # รายวัน×แพลตฟอร์ม×ตำแหน่ง
            "regionDaily": ads.get("regionDaily", []),    # รายวัน×จังหวัด (top 30 ตามงบ)
            "hourly": ads.get("hourly", []),              # รายชั่วโมง (รวม 30 วันล่าสุด)
            "campaignMeta": ads.get("campaignMeta", []),  # สถานะเปิด/ปิด + งบ/วัน
            "adThumbs": ads.get("adThumbs", {}),          # ชื่อ ad → URL รูป creative
            "cumulative": latest_cumulative,     # "ยอดขายสะสม" จากรายงาน = ทุกช่องทาง รายเดือน (ไม่ใช่ FB)
            "fbTotalAllTime": round(sum(sales_by_date.values()), 2),  # FB ล้วน รวมทุกวันที่มีข้อมูล
            "salesDays": sorted(store.keys()),   # วันที่ที่มียอดขายจาก OMSจริง
            "windowDays": 90,
            "adsError": str(ads_err) if ads_err else None,
        }
        if ads_err:
            snapshot = keep_prev_ads(snapshot, sales_by_date)
        if snapshot is None:
            log("  ⛔ ไม่ push fb_ads รอบนี้ — ค่าแอดดึงไม่ได้และยืมของเดิมไม่ได้ "
                "(ปล่อยขึ้นไปจะลบค่าแอดเดิมทิ้งทั้งแดชบอร์ด)")
            send_telegram("⚠️ <b>แดชบอร์ด Facebook: ข้ามการอัปเดตรอบนี้</b>\n"
                          "ค่าแอดดึงไม่ได้ และอ่าน snapshot เดิมมายืมไม่ได้ — "
                          "ไม่ push เพื่อกันค่าแอดเดิมหาย\n"
                          f"<code>{str(ads_err)[:200]}</code>")
        else:
            push("fb_ads", snapshot)

        total_sales = sum(sales_by_date.values())
        total_ad = sum(d["spend"] for d in merged_daily)
        n_camp = len({c["name"] for c in ads["campaignDaily"]})
        log(f"เสร็จ ✓ FB ยอดขาย(Daily Ads + OMS) ฿{total_sales:,.2f} / ค่าแอด ฿{total_ad:,.2f} "
            f"/ {n_camp} แคมเปญ / สะสม ฿{(latest_cumulative or 0):,.2f}")
        if not ads_err:
            mark_synced()
    except Exception as e:
        log(f"ERROR: {e}")
        if "--sales-only" in sys.argv: raise
        send_telegram(f"⚠️ facebook-dashboard-sync error:\n<code>{_html.escape(str(e))[:1500]}</code>")
        sys.exit(1)


if __name__ == "__main__":
    main()
