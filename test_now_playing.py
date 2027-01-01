"""暗号化した仮のmaster.dbで、起動から配信までを通しで確認する。引数でビルド済みexeも試せる。"""
import json, os, re, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

from pyrekordbox.masterdb import MasterDatabase, models
from pyrekordbox.masterdb.database import BLOB, deobfuscate
from sqlalchemy import text
from sqlcipher3 import dbapi2

here = Path(__file__).parent
cmd = [str(Path(sys.argv[1]).resolve())] if len(sys.argv) > 1 and sys.argv[1] != "--online" else [sys.executable, str(here / "now_playing.py")]
tmp = Path(tempfile.mkdtemp())
(tmp / "share/PIONEER").mkdir(parents=True)
(tmp / "share/PIONEER/a.jpg").write_bytes(b"JPEG")
path = tmp / "master.db"
con = dbapi2.connect(str(path)); con.execute(f"PRAGMA key='{deobfuscate(BLOB)}'"); con.execute("CREATE TABLE x(y)"); con.commit(); con.close()
assert not path.read_bytes().startswith(b"SQLite"), "暗号化されていない"
db = MasterDatabase(path)
models.Base.metadata.create_all(db.engine)


def ins(table, **k):
    cols = {c.name: "x" if "CHAR" in str(c.type) or "TEXT" in str(c.type) else 0
            for c in models.Base.metadata.tables[table].columns}
    cols |= {"created_at": "2026-12-30 00:00:00.000 +00:00", "updated_at": "2026-12-30 00:00:00.000 +00:00"} | k
    db.session.execute(text(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join(':' + c for c in cols)})"), cols)
    db.session.commit()


ins("djmdArtist", ID="1", Name="歌手"); ins("djmdArtist", ID="2", Name="作曲P")
ins("djmdContent", ID="10", Title="作曲者あり", ArtistID="1", ComposerID="2", ImagePath="/PIONEER/a.jpg")
ins("djmdContent", ID="11", Title="作曲者なし", ArtistID="1", ComposerID="", ImagePath="")
ins("djmdSongHistory", ID="z", ContentID="11")

env = {**os.environ, "LOCALAPPDATA": str(tmp)}
log = tmp / "adb.log"
if os.name != "nt":  # 偽のadbで呼び出しを記録する
    fake = tmp / "adb"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = devices ] && printf "List\\nS1\\tdevice\\n"\nexit 0\n')
    fake.chmod(0o755)
    env["BROWSER"] = "true"
    env["PATH"] = f"{tmp}:{env['PATH']}"

p = subprocess.Popen([*cmd, str(path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, encoding="utf-8")
try:
    seen = ""
    for line in p.stdout:
        seen += line
        if m := re.search(r"http://127\.0\.0\.1:\d+", line):
            url = m[0]
            break
    else:
        raise SystemExit(seen)
    get = lambda u: urllib.request.urlopen(url + u, timeout=5).read()

    def expect(title, seconds=15):
        for _ in range(seconds * 10):
            now = json.loads(get("/now"))
            if now["title"] == title:
                return now
            time.sleep(.1)
        raise AssertionError(now)

    time.sleep(2)
    assert json.loads(get("/now"))["id"] == 0, "起動前の履歴が出ている"
    ins("djmdSongHistory", ID="a", ContentID="10")
    now = expect("作曲者あり")
    assert now["by"] == "作曲P" and now["art"] and get("/art") == b"JPEG"
    ins("djmdSongHistory", ID="b", ContentID="11")
    now = expect("作曲者なし")
    assert now["by"] == "歌手" and not now["art"]
    assert "曲を待っています".encode() in get("/")
    if os.name != "nt":
        time.sleep(3)
        calls = log.read_text()
        assert calls.count("reverse tcp:8000 tcp:" + url.rsplit(":", 1)[1]) == 1 and calls.count("am start") == 1, calls
    line = next(l for l in p.stdout if "ネット経由で見る場合" in l)
    page = re.search(r"https://\S+#[\w-]+", line)[0]
    assert page.encode() in get("/qr") and b"<svg" in get("/qr")
    if "--online" in sys.argv:  # 本物のntfy.shを通して、ブラウザに出るところまで
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pg = pw.chromium.launch(channel="chrome").new_page()
            pg.goto(url + "/#" + page.split("#")[1])
            pg.wait_for_function("title.textContent === '作曲者なし'", timeout=30000)
            ins("djmdSongHistory", ID="c", ContentID="10")
            pg.wait_for_function("title.textContent === '作曲者あり' && cover.src.startsWith('https://ntfy.sh/')", timeout=30000)
            assert pg.request.get(pg.evaluate("cover.src")).body() == b"JPEG"
            print("ntfy.sh経由 ok")
    if "--decks" in sys.argv:  # 偽のrekordbox.exeのメモリを読ませる（2つ目は構造を少しずらした版）
        for flags in ([], ["-DDRIFT=16"]):
            (tmp / "fake").mkdir(exist_ok=True)
            exe = tmp / "fake" / f"{len(flags)}" / "rekordbox.exe"
            exe.parent.mkdir()
            subprocess.run(["gcc", "-finput-charset=UTF-8", "-fexec-charset=UTF-8", *flags, str(here / "fake_rekordbox.c"), "-o", str(exe)], check=True)
            fake = subprocess.Popen([str(exe)], stdin=subprocess.PIPE)
            start = time.time()
            now = expect("作曲者あり", 60)
            assert now["by"] == "作曲P" and now["art"], now
            print("デッキ読み取り ok", flags, round(time.time() - start, 1), "秒")
            fake.stdin.write(b"1"); fake.stdin.flush()
            assert expect("USBだけの曲 (feat. 見本)")["by"] == "だれか"
            fake.kill(); fake.wait()
            time.sleep(3)
            ins("djmdSongHistory", ID=f"d{len(flags)}", ContentID="11")
            expect("作曲者なし")  # 読めなくなったら履歴に戻る
finally:
    p.kill()

if len(sys.argv) == 1:
    from pyrekordbox.onelibrary import models as usb_models
    from pyrekordbox.onelibrary.database import BLOB as USB_BLOB
    import now_playing as n

    usb = tmp / "usb"
    (usb / "PIONEER/rekordbox").mkdir(parents=True); (usb / "PIONEER/b.jpg").write_bytes(b"USB")
    con = dbapi2.connect(str(usb / "PIONEER/rekordbox/exportLibrary.db")); con.execute(f"PRAGMA key='{deobfuscate(USB_BLOB)}'")
    con.execute("CREATE TABLE x(y)"); con.commit(); con.close()
    lib = n.OneLibrary(usb / "PIONEER/rekordbox/exportLibrary.db")
    usb_models.Base.metadata.create_all(lib.engine)
    for sql in ("INSERT INTO artist (artist_id, name) VALUES (1, '歌手'), (2, 'USB作曲P')", "INSERT INTO image (image_id, path) VALUES (1, '/PIONEER/b.jpg')",
                "INSERT INTO content (content_id, title, artist_id_artist, artist_id_composer, image_id, path, fileName, fileSize, fileType, bitrate, bitDepth, samplingRate) "
                "VALUES (1, 'USBの曲', 1, 2, 1, '/a', 'a', 1, 1, 1, 1, 1)"):
        lib.session.execute(text(sql))
    lib.session.commit()
    n.drives = lambda: [tmp / "なし", usb]
    got = n.from_deck(db, "USBの曲", "歌手")
    assert got["by"] == "USB作曲P" and got["art"].read_bytes() == b"USB", got
    assert n.from_deck(db, "作曲者あり", "歌手")["by"] == "作曲P"
    assert n.from_deck(db, "未登録", "だれか") == {"title": "未登録", "by": "だれか", "art": None}
print("ok")
