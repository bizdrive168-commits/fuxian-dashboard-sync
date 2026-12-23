"""Read Seller Center using its logged-in Chrome session; never log request credentials."""
import json
import os
import re
import signal
import subprocess
import shutil
import time


def _cli():
    return shutil.which('chrome-use') or os.path.expanduser('~/.local/bin/chrome-use')


def _browser():
    return os.environ.get('SHOPEE_SYNC_BROWSER', 'fuxianoffice@gmail.com')


def _bridge_pid(browser):
    """หา process สะพานของ extension เฉพาะโปรไฟล์นี้ (โปรไฟล์อื่นห้ามแตะ)"""
    listed = subprocess.run([_cli(), 'browsers', '--json'], text=True, capture_output=True, timeout=60)
    try:
        rows = (json.loads(listed.stdout).get('data') or {}).get('browsers') or []
    except ValueError:
        return None
    row = next((r for r in rows if browser in (r.get('email'), r.get('id'))), None)
    port = re.search(r':(\d+)/', row.get('wsUrl') or '') if row else None
    if not port:
        return None
    found = subprocess.run(['lsof', '-nP', '-tiTCP:' + port.group(1), '-sTCP:LISTEN'],
                           text=True, capture_output=True, timeout=60)
    for pid in found.stdout.split():
        how = subprocess.run(['ps', '-o', 'command=', '-p', pid], text=True, capture_output=True, timeout=30)
        # ปิดได้เฉพาะสะพานของ chrome-use เท่านั้น — ห้ามพลาดไปฆ่า Chrome หรือบอทตัวอื่น
        if '__nm-host' in how.stdout and 'chrome-use' in how.stdout:
            return int(pid)
    return None


def _revive_bridge(browser):
    """เขี่ยสะพานที่ค้างให้ extension ต่อใหม่

    เจอจริง 21 ก.ย. 69: สะพานค้างมาข้ามคืน สั่งอะไรก็ตอบว่า "tab หาย"
    ทั้งที่ล็อกอินร้านยังดี — ซิงค์ Shopee/Lazada/TikTok ตายเงียบพร้อมกันทั้งวัน
    """
    pid = _bridge_pid(browser)
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    time.sleep(6)  # รอ extension ต่อสะพานใหม่
    return True


def scratch_session(base):
    """ชื่อเซสชันใหม่ทุกรอบ สำหรับงานที่ต้องลง --init-script

    เจอจริง 8 ต.ค. 69: --init-script ลงให้เฉพาะเซสชันที่ไม่เคยมีแท็บ · ชื่อเซสชันเดิมผูกกับแท็บค้างข้ามรอบ
    (session stop แล้วเปิดใหม่ก็ยังกลับไปเกาะแท็บเก่า) = ตัวดักไม่ลง → Lazada cancel "ไม่ได้ข้อมูล" ทุกรอบทั้งที่ล็อกอินดี
    ใช้คู่กับ end_session() เสมอ ไม่งั้นแท็บสะสม
    """
    return '%s-%d-%d' % (base, os.getpid(), int(time.time()))


def end_session(session):
    """ปิดเซสชัน + แท็บที่มันเปิดไว้ (ห้ามใช้ `close` = ปิดทั้ง Chrome)"""
    subprocess.run([_cli(), '--session', session, '--browser', _browser(), 'session', 'stop'],
                   text=True, capture_output=True, timeout=60)


def command(*args, session="shopee-dashboard-sync"):
    def run_once():
        result = subprocess.run(
            [_cli(), '--session', session, '--browser', _browser(), *args, '--json'],
            text=True, capture_output=True, timeout=100,
        )
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise RuntimeError('Chrome returned no structured response') from None

    payload = run_once()
    if not payload.get('success') and _revive_bridge(_browser()):
        payload = run_once()
    if not payload.get('success'):
        # แนบสาเหตุจริงจาก chrome-use (คำสั่ง + code/error) — เดิมกลืนหมด เลยแยกไม่ออกว่าล็อกอินหลุดหรือหา element ไม่เจอ
        detail = str(payload.get('code') or '') + ' ' + str(payload.get('error') or '')[:160]
        raise RuntimeError('Chrome Seller Center session unavailable (%s: %s)' % (args[0] if args else '?', detail.strip()))
    return payload.get('data') or {}


def _eval(script, session):
    """ยิง JS ในแท็บที่ล็อกอินอยู่ — สะพานค้างก็เขี่ยแล้วลองใหม่รอบเดียว"""
    def run_once():
        result = subprocess.run(
            [_cli(), '--session', session, '--browser', _browser(), 'eval', '--stdin', '--json'],
            input=script, text=True, capture_output=True, timeout=100,
        )
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise RuntimeError('Chrome returned no structured response') from None

    payload = run_once()
    if not payload.get('success') and _revive_bridge(_browser()):
        payload = run_once()
    return payload


def fetch_json(page_url, api_fragment, query=None, body_updates=None):
    command('network', 'requests', '--clear')
    command('open', page_url, '--wait-until', 'domcontentloaded')
    request = None
    for _ in range(15):
        captured = command('network', 'requests', '--filter', api_fragment)
        candidates = [r for r in captured.get('requests', []) if r.get('status') == 200]
        if candidates:
            request = candidates[-1]
            break
        time.sleep(2)
    if not request:
        raise RuntimeError('Seller Center data request missing; check shop login')
    body = json.loads(request.get('postData') or '{}')
    if body_updates:
        body.update(body_updates)
    # Tokens stay in memory and stdin, never command arguments or logs.
    script = '''(async () => {
      const url = new URL(%s);
      if (url.origin !== location.origin) throw new Error('Seller origin mismatch');
      for (const [key, value] of Object.entries(%s)) url.searchParams.set(key, value);
      const options = {method: %s};
      if (options.method !== 'GET') {
        options.headers = {'Content-Type':'application/json'};
        options.body = JSON.stringify(%s);
      }
      const response = await fetch(url.toString(), options);
      if (!response.ok) throw new Error('Seller request failed');
      return await response.json();
    })()''' % (json.dumps(request['url']), json.dumps(query or {}), json.dumps(request['method']), json.dumps(body))
    payload = _eval(script, 'shopee-dashboard-sync')
    response = (payload.get('data') or {}).get('result')
    if not payload.get('success') or not isinstance(response, dict) or response.get('code') != 0:
        raise RuntimeError('Seller data not available from logged-in Chrome')
    return response


def evaluate(script, session='shopee-dashboard-sync'):
    payload = _eval(script, session)
    if not payload.get('success'):
        raise RuntimeError('Seller Center request failed in Chrome')
    return (payload.get('data') or {}).get('result')
