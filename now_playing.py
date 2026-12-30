"""rekordboxで再生中の曲を、USBかインターネット経由でスマホに表示する。"""
import json
import os
import re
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
TUNNEL_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
TOOLS = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "rekordbox-now-playing"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
TRACK_FILE = APP_DIR / "current_track.txt"  # rkbx_linkの出力。あれば履歴より優先する

SELECT = """SELECT c.Title, a.Name, p.Name, c.ImagePath FROM djmdContent c
LEFT JOIN djmdArtist a ON a.ID = c.ArtistID
LEFT JOIN djmdArtist p ON p.ID = c.ComposerID """

current = {"id": 0, "title": "", "by": "", "art": None}
public_url = None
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
def find_cloudflared():
    if found := shutil.which("cloudflared"):
        return found
    exe = TOOLS / "cloudflared.exe"
    if not exe.exists():
        print("初回の準備：ネット接続ツール（Cloudflare公式のcloudflared）をダウンロードしています…")
        TOOLS.mkdir(parents=True, exist_ok=True)
        part = exe.with_suffix(".part")  # 途中で切れたファイルを本物として使わない
        urllib.request.urlretrieve(TUNNEL_URL, part)
        part.replace(exe)
    return str(exe)


def wait_for_dns(host):
    # 発行直後に開くと「見つからない」がスマホ側に記憶されるので、引けるようになるまでQRを出さない
    request = urllib.request.Request(f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
                                     headers={"Accept": "application/dns-json", "User-Agent": "now-playing"})
    for _ in range(30):
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                if json.load(response).get("Answer"):
                    return
        except OSError:
            pass
        time.sleep(1)


def open_tunnel(port):
    global public_url
    failed = False
    while True:
        try:
            p = subprocess.Popen([find_cloudflared(), "tunnel", "--url", f"http://127.0.0.1:{port}"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
            url = None
            for line in p.stderr:  # 読み続けないとcloudflaredが止まる
                if m := re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", line):
                    url = m[0]
                if url and url != public_url and "Registered tunnel connection" in line:
                    wait_for_dns(url.removeprefix("https://"))
                    public_url, failed = url, False
                    print(f"ネット経由で見る場合：{url}（QRコード：http://127.0.0.1:{port}/qr）")
                    if not usb_connected.is_set():
                        webbrowser.open(f"http://127.0.0.1:{port}/qr")
            reason = "接続ツールが終了しました"
        except Exception as e:
            reason = e
        public_url = None
        if not failed:
            failed = True
            print(f"ネット経由の準備に失敗しました。続けて試します：{reason}")
        time.sleep(10)


# ---- 表示 ----
QR_PAGE = """<!DOCTYPE html>
<html lang="ja"><meta charset="utf-8"><title>スマホで開く</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0;min-height:100vh;display:grid;place-content:center;justify-items:center;gap:20px;padding:24px;background:#17101c;color:#fbf4f7;font:500 18px/1.6 "Yu Gothic UI",sans-serif;text-align:center}
h1{margin:0;font-size:32px}svg{width:min(80vw,360px);height:auto;background:#fff}p{margin:0;overflow-wrap:anywhere}</style>
<h1>スマホのカメラで読み取ってください</h1>%s<p>%s</p><p>開いたら、このタブは閉じて大丈夫です。</p></html>"""

PAGE = """<!DOCTYPE html>
<html lang="ja"><meta charset="utf-8"><title>いま流れてる曲</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<link rel="icon" href="data:,">
<style>
:root{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
[hidden]{display:none!important}
html,body{height:100%}
body{margin:0;background:#17101c;color:#fbf4f7;font:500 16px/1.6 "Noto Sans CJK JP","Noto Sans JP",sans-serif;overflow:hidden auto}
#back{position:fixed;inset:-60px;width:calc(100% + 120px);height:calc(100% + 120px);object-fit:cover;filter:blur(44px) brightness(.38) saturate(1.25);z-index:-1}
main{min-height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:clamp(20px,4vh,44px);padding:max(24px,env(safe-area-inset-top)) max(24px,env(safe-area-inset-right)) max(24px,env(safe-area-inset-bottom)) max(24px,env(safe-area-inset-left))}
#sleeve{width:min(100%,56vh,560px);aspect-ratio:1;flex:none;display:grid;place-items:center;background:#2a1b31;box-shadow:0 24px 60px #0009}
#cover{width:100%;height:100%;object-fit:cover}
svg{width:86%}
#text{width:min(100%,560px)}
h1{margin:0;font-weight:900;font-size:20vmin;line-height:1.12;overflow-wrap:anywhere;text-wrap:balance}
p{margin:.45em 0 0;font-size:clamp(22px,6.4vmin,40px);line-height:1.35;color:#d3c3cf;overflow-wrap:anywhere}
#lost{font-size:16px;color:#ff8a9a}
#hint{font-size:16px}
:root:fullscreen #hint{display:none}
@media (orientation:landscape) and (max-height:620px){main{flex-direction:row}#sleeve{width:min(46%,78vh)}#text{flex:0 1 560px}}
</style>
<img id="back" alt="" hidden>
<main>
<div id="sleeve"><img id="cover" alt="" hidden>
<svg id="disc" viewBox="0 0 200 200" aria-hidden="true"><circle cx="100" cy="100" r="98" fill="#0d0810"/><g fill="none" stroke="#3b2a43"><circle cx="100" cy="100" r="86"/><circle cx="100" cy="100" r="74"/><circle cx="100" cy="100" r="62"/><circle cx="100" cy="100" r="50"/></g><circle cx="100" cy="100" r="36" fill="#ff5d73"/><circle cx="100" cy="100" r="5" fill="#17101c"/></svg></div>
<div id="text" aria-live="polite"><h1 id="title">曲を待っています</h1><p id="by"></p><p id="lost" hidden>PCとの接続が切れています</p><p id="hint">画面をタップすると全画面になります</p></div>
</main>
<script>
const $ = id => document.getElementById(id);
let id = 0;
$("hint").hidden = !document.fullscreenEnabled;  // iPhoneなど全画面にできない機種
// 画面に収まる範囲で、曲名をできるだけ大きくする
function fit() {
  for (let px = Math.min(innerWidth, innerHeight) * .2; px >= 28; px -= 2) {
    $("title").style.fontSize = px + "px";
    if (document.querySelector("main").offsetHeight <= innerHeight) break;
  }
}
addEventListener("resize", fit);
document.addEventListener("fullscreenchange", fit);
fit();
async function poll() {
  try {
    const t = await (await fetch("/now", { signal: AbortSignal.timeout(5000) })).json();
    $("lost").hidden = true;
    if (t.id && t.id !== id) {
      id = t.id;
      $("title").textContent = t.title || "（曲名なし）";
      $("by").textContent = t.by;
      for (const el of [$("cover"), $("back")]) { el.hidden = !t.art; if (t.art) el.src = "/art?" + id; }
      $("disc").toggleAttribute("hidden", t.art);
      fit();
    }
  } catch { $("lost").hidden = false; }
  setTimeout(poll, 1000);
}
poll();
const awake = () => document.visibilityState === "visible" && navigator.wakeLock?.request("screen").catch(() => {});
document.addEventListener("visibilitychange", awake);
document.addEventListener("click", () => {
  awake();
  // 全画面はタップなしでは始められない（ブラウザの制限）
  if (!document.fullscreenElement) document.documentElement.requestFullscreen?.({ navigationUI: "hide" }).catch(() => {});
});
awake();
</script></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        now, path = current, self.path.split("?")[0]
        if path == "/":
            self.reply("text/html; charset=utf-8", PAGE.encode())
        elif path == "/now":
            self.reply("application/json", json.dumps({**now, "art": bool(now["art"])}).encode())
        elif path == "/qr" and public_url:
            svg = segno.make(public_url).svg_inline(scale=8, border=4, omitsize=True)
            self.reply("text/html; charset=utf-8", (QR_PAGE % (svg, public_url)).encode())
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
    sys.stdout.reconfigure(encoding=None if sys.stdout.isatty() else "utf-8", line_buffering=True)
    print("いま流れてる曲（終了するときはこの画面を閉じてください）\n")
    db = MasterDatabase(sys.argv[1] if len(sys.argv) > 1 else None)  # 引数はテスト用
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=connect_phone, args=(port,), daemon=True).start()
    threading.Thread(target=open_tunnel, args=(port,), daemon=True).start()
    print(f"このPCで見る場合：http://127.0.0.1:{port}/")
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
