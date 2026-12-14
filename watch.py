"""クリニック初診予約の空き監視。空きが新しく出たら通知する。

使い方:
  python watch.py            # 常時監視(INTERVAL秒ごと)
  python watch.py --once     # 1回だけ確認
  python watch.py --test     # 通知テスト

設定(環境変数、または同じフォルダの .env に KEY=VALUE で記述):
  CLINIC_URL       予約サイトのURL(必須)
  NTFY_TOPIC       ntfy.sh のトピック名(スマホアプリ ntfy で購読)
  DISCORD_WEBHOOK  Discord Webhook URL
  PROXY_SERVER     日本国内のプロキシ(例 http://host:port)。サイトは海外IPを拒否する
  PROXY_USERNAME / PROXY_PASSWORD  プロキシ認証(任意)
  INTERVAL         確認間隔(秒、既定 60)
通知先が未設定でも Windows のトースト通知とコンソール表示は行う。
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env_file(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


load_env_file(os.path.join(HERE, ".env"))

URL = os.environ["CLINIC_URL"]
WEEKS = 3  # 予約は2週間先まで。余裕を持って3週分見る
INTERVAL = int(os.environ.get("INTERVAL", "60"))
FAIL_ALERT = 5  # この回数連続で失敗したらエラー通知する
BASE = HERE
STATE = os.path.join(BASE, "state.json")
DEBUG_DIR = os.path.join(BASE, "debug")

sys.stdout.reconfigure(encoding="utf-8")


class Blocked(Exception):
    """海外IPなどの理由でサイトにアクセス拒否された。"""


def parse_calendar(page, today):
    """表示中の週のカレンダーから、空き枠 'YYYY-MM-DD HH:MM' のリストを返す。

    セルは3種類: 予約済 <td><span>×</span></td> / 休診 <td class="calendar-none"> /
    空き <td rdate=.. rtime=.. class="td-calendar-empty"><span class="calendar-ok">(テキストは空)。
    """
    data = page.evaluate(
        """() => {
        const t = document.querySelector('table.calendar-grid');
        const heads = [...t.querySelectorAll('tr.calendar-title th')].slice(1).map(e => e.firstChild.textContent.trim());
        const rows = [...t.querySelectorAll('tr.calendar-day')].map(tr => ({
            time: tr.querySelector('th').textContent.trim().replace('-', ''),
            cells: [...tr.querySelectorAll('td')].map(td => ({
                none: td.classList.contains('calendar-none'),
                text: td.textContent.trim(),
                rdate: td.getAttribute('rdate'),
                rtime: td.getAttribute('rtime'),
            }))
        }));
        return {heads, rows};
    }"""
    )
    found = []
    for r in data["rows"]:
        for head, cell in zip(data["heads"], r["cells"]):
            if cell["rdate"] and cell["rtime"]:
                found.append(f"{cell['rdate']} {cell['rtime'][:5]}")
                continue
            # 想定外の表示(○などの文字)も見逃さないよう、×・休診以外は空きとみなす
            if cell["none"] or cell["text"] in ("", "×", "✕", "-", "－"):
                continue
            m, d = map(int, re.match(r"(\d+)/(\d+)", head).groups())
            year = today.year + (1 if m < today.month - 6 else 0)
            found.append(f"{year}-{m:02d}-{d:02d} {r['time']}")
    return found


def fetch_slots(doctor=None):
    """初診の空き枠を返す。doctor を指定すると再診(その医師)の空き枠を返す(動作確認用)。"""
    today = dt.date.today()
    slots = set()
    with sync_playwright() as p:
        proxy = None
        if os.environ.get("PROXY_SERVER"):
            proxy = {"server": os.environ["PROXY_SERVER"]}
            if os.environ.get("PROXY_USERNAME"):
                proxy["username"] = os.environ["PROXY_USERNAME"]
                proxy["password"] = os.environ.get("PROXY_PASSWORD", "")
        browser = p.chromium.launch(proxy=proxy)
        page = browser.new_context(viewport={"width": 420, "height": 900}, is_mobile=True).new_page()
        page.set_default_timeout(30000)
        try:
            return sorted(_scrape(page, today, slots, doctor))
        except Exception:
            _dump(page)
            raise
        finally:
            browser.close()


def _dump(page):
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        page.screenshot(path=os.path.join(DEBUG_DIR, "page.png"), full_page=True)
        with open(os.path.join(DEBUG_DIR, "page.html"), "w", encoding="utf-8") as f:
            f.write(page.content())
        print(f"[デバッグ] url={page.url} title={page.title()!r}", flush=True)
    except Exception as e:
        print(f"[デバッグ保存失敗] {e!r}", flush=True)


def _scrape(page, today, slots, doctor=None):
    page.goto(URL)
    if "Access from overseas is prohibited" in page.content():
        raise Blocked("海外IPからのアクセスが拒否されました。日本国内のIPから実行してください")
    if doctor:
        page.get_by_text("再診のご予約").first.click()
        page.locator("label", has_text=doctor).first.click()
    else:
        page.get_by_text("初診のご予約").first.click()
        page.get_by_text("確認しました").first.click()
    page.locator("#next_button_menu").click()
    page.wait_for_selector("table.calendar-grid", state="visible")
    for i in range(WEEKS):
        slots.update(parse_calendar(page, today))
        nxt = page.locator(".calendar-next-week")
        if i == WEEKS - 1 or not nxt.is_visible():
            break
        first = page.locator("tr.calendar-title th").nth(1).inner_text()
        nxt.click()
        page.wait_for_function(
            "old => document.querySelectorAll('tr.calendar-title th')[1].innerText !== old", arg=first
        )
    return slots


def notify(msg, title="Slot available"):
    print(f"[通知] {msg}", flush=True)
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}",
            data=msg.encode("utf-8"),
            headers={"Title": title, "Click": URL, "Priority": "high"},
        )
        urllib.request.urlopen(req, timeout=15)
    hook = os.environ.get("DISCORD_WEBHOOK")
    if hook:
        req = urllib.request.Request(
            hook,
            data=json.dumps({"content": f"{msg}\n{URL}"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "clinic-watch"},
        )
        urllib.request.urlopen(req, timeout=15)
    ps = (
        "[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime];"
        "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
        "$t=$x.GetElementsByTagName('text');"
        "$t[0].AppendChild($x.CreateTextNode('予約に空きが出ました')) | Out-Null;"
        f"$t[1].AppendChild($x.CreateTextNode('{msg[:200]}')) | Out-Null;"
        "$n=[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('clinic-watch');"
        "$n.Show([Windows.UI.Notifications.ToastNotification]::new($x))"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], timeout=20, capture_output=True)
    except Exception:
        pass


def _safe_notify(msg, title):
    try:
        notify(msg, title)
    except Exception as e:
        print(f"[通知失敗] {e!r}", flush=True)


def load_prev(path):
    try:
        with open(path, encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def check(doctor=None):
    state = os.path.join(HERE, f"state_{doctor}.json") if doctor else STATE
    label = f"再診({doctor})" if doctor else "初診"
    slots = fetch_slots(doctor)
    prev = load_prev(state)
    new = [s for s in slots if s not in prev]
    stamp = dt.datetime.now().strftime("%m/%d %H:%M")
    print(f"[{stamp}] 空き {len(slots)} 件 / 新規 {len(new)} 件", flush=True)
    if new:
        notify(f"{label}に空き: " + ", ".join(new[:10]) + (" ..." if len(new) > 10 else ""))
    with open(state, "w", encoding="utf-8") as f:
        json.dump(slots, f, ensure_ascii=False)


def keep_awake_windows():
    """Windows で長時間監視を止めないための設定(このプロセスの実行中のみ有効)。"""
    if os.name != "nt":
        return
    import ctypes

    k = ctypes.windll.kernel32
    # コンソールをクリックすると選択モードになり print が止まる(=監視が止まる)ため、簡易編集モードを無効化
    h = k.GetStdHandle(-10)
    mode = ctypes.c_uint32()
    if k.GetConsoleMode(h, ctypes.byref(mode)):
        k.SetConsoleMode(h, (mode.value & ~0x0040) | 0x0080)
    # 実行中は操作がなくてもスリープしないようにする(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    k.SetThreadExecutionState(0x80000000 | 0x00000001)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--duration", type=float, help="指定分数で終了(CI用)")
    ap.add_argument("--doctor", help="動作確認用: 初診の代わりに指定医師の再診枠を監視(例: 水田医師)")
    a = ap.parse_args()
    if a.test:
        notify("テスト通知です")
        return
    if not a.once:
        keep_awake_windows()
    end = time.time() + a.duration * 60 if a.duration else None
    ok = False
    fails = 0
    while True:
        try:
            check(a.doctor)
            ok = True
            if fails >= FAIL_ALERT:
                _safe_notify("監視が復旧しました", "clinic-watch recovered")
            fails = 0
        except Exception as e:
            fails += 1
            print(f"[エラー] {e if isinstance(e, Blocked) else repr(e)}", flush=True)
            if fails == FAIL_ALERT:
                _safe_notify(f"監視エラーが{fails}回続いています: {str(e)[:150]}", "clinic-watch error")
            if isinstance(e, Blocked) and (a.once or end):
                break
        if a.once or (end and time.time() + INTERVAL > end):
            break
        time.sleep(INTERVAL)
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
