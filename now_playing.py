"""rekordboxで再生中の曲を、USBでつないだAndroidスマホに表示する。"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pyrekordbox.masterdb import MasterDatabase
from sqlalchemy import text

PHONE_PORT = 8000
ADB_URL = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"
APP_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
TRACK_FILE = APP_DIR / "current_track.txt"  # rkbx_linkの出力。あれば履歴より優先する

SELECT = """SELECT c.Title, a.Name, p.Name, c.ImagePath FROM djmdContent c
LEFT JOIN djmdArtist a ON a.ID = c.ArtistID
LEFT JOIN djmdArtist p ON p.ID = c.ComposerID """

current = {"id": 0, "title": "", "by": "", "art": None}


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
    home = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "rekordbox-now-playing"
    adb = home / "platform-tools" / "adb.exe"
    if not adb.exists():
        print("初回の準備：スマホ接続ツール（Google公式のadb）をダウンロードしています…")
        home.mkdir(parents=True, exist_ok=True)
        archive, _ = urllib.request.urlretrieve(ADB_URL)
        with zipfile.ZipFile(archive) as z:
            z.extractall(home)
        os.remove(archive)
    return str(adb)


def connect_phone(port):
    try:
        adb = find_adb()
        # 常駐するadbサーバーにパイプを握られると固まるので、起動だけは出力を捨てる
        subprocess.run([adb, "start-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except Exception as e:
        print(f"スマホ接続の準備に失敗しました。ネット接続を確認して、起動し直してください：{e}")
        return
    print("スマホをUSBでつないでください。")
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
            print("スマホとつながりました。")
            if serial not in opened:  # 差し直しのたびにタブを増やさない
                opened.add(serial)
                subprocess.run([adb, "-s", serial, "shell", "am", "start", "-a", "android.intent.action.VIEW",
                                "-d", f"http://localhost:{PHONE_PORT}/"], capture_output=True)
        before = devices
        time.sleep(2)


# ---- 表示 ----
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
