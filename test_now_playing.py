"""暗号化した仮のmaster.dbで、起動から配信までを通しで確認する。引数でビルド済みexeも試せる。"""
import json, os, re, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

from pyrekordbox.masterdb import MasterDatabase, models
from pyrekordbox.masterdb.database import BLOB, deobfuscate
from sqlalchemy import text
from sqlcipher3 import dbapi2

here = Path(__file__).parent
cmd = [str(Path(sys.argv[1]).resolve())] if len(sys.argv) > 1 else [sys.executable, str(here / "now_playing.py")]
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

env = dict(os.environ)
log = tmp / "adb.log"
if os.name != "nt":  # 偽のadbで呼び出しを記録する
    fake = tmp / "adb"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$1" = devices ] && printf "List\\nS1\\tdevice\\n"\nexit 0\n')
    fake.chmod(0o755)
    fake = tmp / "cloudflared"
    fake.write_text("#!/bin/sh\necho 'POST https://api.trycloudflare.com/tunnel' >&2\necho '| https://test-abc.trycloudflare.com |' >&2\necho 'INF Registered tunnel connection' >&2\nexec sleep 60\n")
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

    def expect(title):
        for _ in range(100):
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
    for line in p.stdout:  # Windowsでは本物のcloudflaredを取得して、外から見えることまで確かめる
        print(line, end="")
        if m := re.search(r"https://\S+\.trycloudflare\.com", line):
            break
    else:
        raise SystemExit("トンネルが開かない")
    assert m[0].encode() in get("/qr") and b"<svg" in get("/qr")
    if os.name == "nt":
        time.sleep(10)
        for _ in range(20):
            try:
                req = urllib.request.Request(m[0] + "/now", headers={"User-Agent": "Mozilla/5.0"})
                assert json.loads(urllib.request.urlopen(req, timeout=5).read()) == now
                break
            except OSError as e:
                print(e); time.sleep(5)
        else:
            raise SystemExit("外から見えない")
        print("トンネル経由 ok")
    else:
        assert m[0] == "https://test-abc.trycloudflare.com", m[0]
finally:
    p.kill()

if len(sys.argv) == 1:
    import now_playing as n
    assert n.from_file(db, "作曲者あり\r\n歌手\r\n")["by"] == "作曲P"
    assert n.from_file(db, "未登録\nだれか\n") == {"title": "未登録", "by": "だれか", "art": None}
    assert n.from_file(db, "") is None
print("ok")
