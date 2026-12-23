"""แกะข้อความสรุปยอดรายวันจากกลุ่ม Telegram → ยอดขาย Facebook (และช่องอื่นถ้าต้องใช้)

รูปแบบข้อความ (ทีมโพสต์ทุกวัน):

    18/7/69

    FB = 43,320.00 บาท
    Tiktok = 6,155.95 บาท
    Line (168) = 3,180.00 บาท
    shopee = 5,830.00 บาท
    Lazada = 0 บาท

    รวม = 58,485.95 บาท
    ยอดขายสะสม = 1,118,669.86 บาท

วันที่เป็น พ.ศ. แบบย่อ (69 = 2569 = ค.ศ. 2026)
"""
import re
import datetime

# ตัวคั่นชื่อ-ยอด: ทีมใช้ "=" มาตลอด แต่บางคนพิมพ์ ":" หรือ "：" (คีย์บอร์ดไทย/จีน)
_SEP = r"[=:：]"

# บรรทัดยอดต่อช่องทาง: "FB = 43,320.00 บาท" / "Line (168) : 3,180 บาท"
_LINE_RE = re.compile(
    rf"^\s*[^\wA-Za-z]*(?P<name>[A-Za-z][A-Za-z0-9 ()._-]*?)\s*{_SEP}\s*"
    r"(?P<amount>[\d,]+(?:\.\d+)?)\s*(?:บาท)?\s*$",
    re.MULTILINE,
)
# วันที่ "18/7/69" หรือ "18/07/2569"
_DATE_RE = re.compile(r"(?P<d>\d{1,2})/(?P<m>\d{1,2})/(?P<y>\d{2,4})")

# วันที่แบบไทย "18 ก.ค. 69" / "18 กรกฎาคม 2569"
_TH_MONTHS = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.',
              'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.']
_TH_FULL = ['มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
            'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม']
# ชื่อเดือนไทยมีสระ/วรรณยุกต์ปนด้วย (กรกฎาคม) ต้องครอบทั้งช่วง ไม่ใช่แค่ ก-ฮ
_TH_DATE_RE = re.compile(
    r"(?P<d>\d{1,2})\s*(?P<mon>[ก-๎]+\.?\s?[ก-๎]*\.?)\s*(?P<y>\d{2,4})")


def _thai_month_no(token: str):
    """ชื่อเดือนไทย (ย่อ/เต็ม) → 1-12, คืน None ถ้าไม่ใช่เดือน"""
    t = token.replace(' ', '')
    for i, m in enumerate(_TH_MONTHS, 1):
        if t.startswith(m) or t.startswith(m.replace('.', '')):
            return i
    for i, m in enumerate(_TH_FULL, 1):
        if t.startswith(m):
            return i
    return None

# ชื่อช่องทางในข้อความ → key มาตรฐาน
_CHANNEL_MAP = {
    "fb": "facebook",
    "facebook": "facebook",
    "tiktok": "tiktok",
    "shopee": "shopee",
    "lazada": "lazada",
    "line": "line",
}


def _to_year_ce(y: int) -> int:
    """พ.ศ.ย่อ/เต็ม → ค.ศ. (69→2569→2026, 2569→2026, 2026→2026)"""
    if y < 100:
        y += 2500
    if y > 2400:
        y -= 543
    return y


def parse_summary(text: str):
    """คืน {"date": "YYYY-MM-DD", "channels": {"facebook": 43320.0, ...},
    "total": 58485.95, "cumulative": 1118669.86} หรือ None ถ้าไม่ใช่ข้อความสรุปยอด"""
    if not text or not re.search(_SEP, text):
        return None

    date = None
    m = _DATE_RE.search(text)
    if m:
        try:
            date = datetime.date(_to_year_ce(int(m.group("y"))), int(m.group("m")), int(m.group("d")))
        except ValueError:
            date = None
    if date is None:
        tm = _TH_DATE_RE.search(text)
        if tm:
            mon = _thai_month_no(tm.group("mon"))
            if mon:
                try:
                    date = datetime.date(_to_year_ce(int(tm.group("y"))), mon, int(tm.group("d")))
                except ValueError:
                    date = None
    if date is None:
        return None

    channels = {}
    total = None
    cumulative = None
    for lm in _LINE_RE.finditer(text):
        raw_name = lm.group("name").strip().lower()
        amount = float(lm.group("amount").replace(",", ""))
        base = re.split(r"[ (]", raw_name)[0]
        key = _CHANNEL_MAP.get(base)
        if key:
            channels[key] = channels.get(key, 0.0) + amount

    # รวม/สะสม เป็นภาษาไทย — จับแยก
    for line in text.splitlines():
        parts = re.split(_SEP, line, maxsplit=1)
        if len(parts) < 2:
            continue
        name, val = parts[0], parts[1]
        name = name.strip()
        try:
            amount = float(val.replace("บาท", "").replace(",", "").strip())
        except ValueError:
            continue
        if "สะสม" in name:
            cumulative = amount
        elif name in ("รวม", "รวมทั้งหมด", "ยอดรวม"):
            total = amount

    if not channels:
        return None
    return {"date": date.strftime("%Y-%m-%d"), "channels": channels,
            "total": total, "cumulative": cumulative}
