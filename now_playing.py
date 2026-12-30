"""rekordboxで再生中の曲を、USBかインターネット経由でスマホに表示する。"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import segno
from pyrekordbox.masterdb import MasterDatabase
from sqlalchemy import text

PHONE_PORT = 8000
ADB_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
NTFY = "https://ntfy.sh"
PAGES = "https://yu-kod.github.io/rekordbox-now-playing/"
TOOLS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "rekordbox-now-playing"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
TRACK_FILE = APP_DIR / "current_track.txt"  # rkbx_linkの出力。あれば履歴より優先する

SELECT = """SELECT c.Title, a.Name, p.Name, c.ImagePath FROM djmdContent c
LEFT JOIN djmdArtist a ON a.ID = c.ArtistID
LEFT JOIN djmdArtist p ON p.ID = c.ComposerID """

current = {"id": 0, "title": "", "by": "", "art": None}
topic = ""
usb_connected = threading.Event()


# ---- rekordbox ----
def query(db, sql, **params):
    try:
        return db.session.execute(text(sql), params).first()
    finally:
        db.session.rollback()  # 読み取りトランザクションを残さない


def track(db, row):
    title, artist, composer, image = row
    art = Path(db.share_directory) / image.lstrip("/\\") if image else None
    return {"title": title or "", "by": composer or artist or "",
            "art": art if art and art.is_file() else None}


def last_history(db):
    return query(db, "SELECT max(rowid) FROM djmdSongHistory")[0] or 0


def from_history(db, rowid):
    row = query(db, SELECT + "JOIN djmdSongHistory h ON h.ContentID = c.ID WHERE h.rowid = :r", r=rowid)
    return track(db, row) if row else None


def from_file(db, content):
    title, artist = (content.split("\n") + [""])[:2]
    title, artist = title.strip(), artist.strip()
    if not title:
        return None
    row = query(db, SELECT + "WHERE c.Title = :t AND c.rb_local_deleted = 0 "
                "ORDER BY (coalesce(a.Name, '') = :a) DESC LIMIT 1", t=title, a=artist)
    return track(db, row) if row else {"title": title, "by": artist, "art": None}


def watch(db):
    global current
    use_file = TRACK_FILE.exists()
    print("曲の取得元：" + ("rkbx_link" if use_file else "rekordboxの再生履歴（再生開始から約1分後に切り替わります）"))
    seen = None if use_file else last_history(db)  # 起動前の履歴は「今の曲」ではない
    problem = None
    while True:
        try:
            now = TRACK_FILE.read_text("utf-8") if use_file else last_history(db)
            if now != seen:
                found = from_file(db, now) if use_file else from_history(db, now)
                if found:
                    current = {"id": time.time_ns() // 1_000_000, **found}
                    print(f"♪ {found['title']} / {found['by']}")
                seen = now
            problem = None
        except Exception as e:  # ロック中や書き込み途中は次の周回で読み直す
            if str(e) != problem:
                problem = str(e)
                print(f"読み取りに失敗しました。続けて試します：{problem}")
        time.sleep(1)


# ---- スマホ（adb） ----
def find_adb():
    if found := shutil.which("adb"):
        return found
    adb = TOOLS / "platform-tools" / "adb.exe"
    if not adb.exists():
        print("初回の準備：スマホ接続ツール（Google公式のadb）をダウンロードしています…")
        TOOLS.mkdir(parents=True, exist_ok=True)
        archive, _ = urllib.request.urlretrieve(ADB_URL)
        with zipfile.ZipFile(archive) as z:
            z.extractall(TOOLS)
        os.remove(archive)
    return str(adb)


def connect_phone(port):
    try:
        adb = find_adb()
        # 常駐するadbサーバーにパイプを握られると固まるので、起動だけは出力を捨てる
        subprocess.run([adb, "start-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except Exception as e:
        print(f"USB接続の準備に失敗しました。USBを使う場合は、ネット接続を確認して起動し直してください：{e}")
        return
    print("USBで使う場合は、スマホをつないでください。")
    opened, before = set(), {}
    while True:
        out = subprocess.run([adb, "devices"], capture_output=True, text=True).stdout
        devices = dict(line.split("\t") for line in out.splitlines() if "\t" in line)
        for serial, state in devices.items():
            if before.get(serial) == state:
                continue
            if state == "unauthorized":
                print("スマホの画面で「USBデバッグを許可」を押してください。")
            if state != "device":
                continue
            r = subprocess.run([adb, "-s", serial, "reverse", f"tcp:{PHONE_PORT}", f"tcp:{port}"],
                               capture_output=True, text=True)
            if r.returncode:
                print(f"スマホとの接続に失敗しました：{r.stderr.strip()}")
                devices[serial] = "retry"
                continue
            usb_connected.set()
            print("スマホとUSBでつながりました。")
            if serial not in opened:  # 差し直しのたびにタブを増やさない
                opened.add(serial)
                subprocess.run([adb, "-s", serial, "shell", "am", "start", "-a", "android.intent.action.VIEW",
                                "-d", f"http://localhost:{PHONE_PORT}/"], capture_output=True)
        before = devices
        time.sleep(2)


# ---- スマホ（インターネット） ----
def publish():
    """現在の曲をntfy.shへ送る。スマホのページはそこから受け取る。"""
    sent = too_big = None
    failed = False
    while True:
        now = current
        if now is sent:
            time.sleep(.5)
            continue
        message = json.dumps({k: now[k] for k in ("id", "title", "by")})
        try:
            if now["art"] and now is not too_big:
                request = urllib.request.Request(f"{NTFY}/{topic}", now["art"].read_bytes(), method="PUT",
                                                 headers={"Message": message, "Filename": "cover.jpg"})
            else:
                request = urllib.request.Request(f"{NTFY}/{topic}", message.encode())
            urllib.request.urlopen(request, timeout=15).close()
            sent = now
            if failed:
                print("ネット経由の送信が復旧しました。")
            failed = False
        except Exception as e:
            if getattr(e, "code", None) == 413 and now["art"]:  # 大きすぎるジャケットは諦めて曲名だけ送る
                too_big = now
                continue
            if not failed:
                print(f"ネット経由の送信に失敗しました。続けて試します（USB接続には影響しません）：{e}")
            failed = True
            time.sleep(5)


def load_topic():
    file = TOOLS / "topic.txt"  # 毎回同じにして、スマホ側はページを開き直すだけで済むようにする
    if not file.exists():
        TOOLS.mkdir(parents=True, exist_ok=True)
        file.write_text(secrets.token_urlsafe(16))
    return file.read_text().strip()


def show_qr(port):
    if not usb_connected.wait(8):
        webbrowser.open(f"http://127.0.0.1:{port}/qr")


# ---- 表示 ----
PAGE = Path(__file__).with_name("docs") / "index.html"
QR_PAGE = """<!DOCTYPE html>
<html lang="ja"><meta charset="utf-8"><title>スマホで開く</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0;min-height:100vh;display:grid;place-content:center;justify-items:center;gap:20px;padding:24px;background:#17101c;color:#fbf4f7;font:500 18px/1.6 "Yu Gothic UI",sans-serif;text-align:center}
h1{margin:0;font-size:32px}svg{width:min(80vw,360px);height:auto;background:#fff}p{margin:0;overflow-wrap:anywhere}</style>
<h1>スマホのカメラで読み取ってください</h1>%s<p>%s</p><p>開いたら、このタブは閉じて大丈夫です。</p></html>"""

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        now, path = current, self.path.split("?")[0]
        if path == "/":
            self.reply("text/html; charset=utf-8", PAGE.read_bytes())
        elif path == "/now":
            self.reply("application/json", json.dumps({**now, "art": bool(now["art"])}).encode())
        elif path == "/qr":
            url = f"{PAGES}#{topic}"
            svg = segno.make(url).svg_inline(scale=8, border=4, omitsize=True)
            self.reply("text/html; charset=utf-8", (QR_PAGE % (svg, url)).encode())
        elif path == "/art" and now["art"]:
            self.reply("image/jpeg", now["art"].read_bytes())
        else:
            self.send_error(404)

    def reply(self, kind, body):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    global topic
    sys.stdout.reconfigure(encoding=None if sys.stdout.isatty() else "utf-8", line_buffering=True)
    print("いま流れてる曲（終了するときはこの画面を閉じてください）\n")
    db = MasterDatabase(sys.argv[1] if len(sys.argv) > 1 else None)  # 引数はテスト用
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=connect_phone, args=(port,), daemon=True).start()
    topic = load_topic()
    threading.Thread(target=publish, daemon=True).start()
    threading.Thread(target=show_qr, args=(port,), daemon=True).start()
    print(f"このPCで見る場合：http://127.0.0.1:{port}/")
    print(f"ネット経由で見る場合：{PAGES}#{topic}（QRコード：http://127.0.0.1:{port}/qr）")
    watch(db)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except FileNotFoundError as e:
        print(f"\nrekordbox 6 / 7 のデータが見つかりません。rekordboxを一度起動してから試してください。\n{e}")
        input("Enterキーで閉じます")
    except Exception:
        traceback.print_exc()
        input("\nエラーで止まりました。Enterキーで閉じます")
