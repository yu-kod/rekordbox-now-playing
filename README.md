# いま流れてる曲

rekordbox 6 / 7（Windows）で再生中の曲の曲名・作曲者・ジャケットを、USBかインターネット経由でスマホに表示します。

> [!WARNING]
> 個人が作った実験的なツールです。動作は一切保証しません。使用によって生じた損害についても責任を負いません。自己責任でお使いください。
> AlphaTheta / Pioneer DJの公式ツールではなく、rekordboxのアップデートで突然動かなくなることがあります。

## 使い方

Releasesから `now-playing.exe` をダウンロードして、ダブルクリックします。

- **インターネットで使う：** PCに出るQRコードを、スマホのカメラで読み取ります。PCとスマホは別々の回線でも使えます。
- **USBで使う（Android）：** 「USBデバッグ」をオンにしてPCにつなぎ、「USBデバッグを許可」を押すと、ブラウザが自動で開きます。会場の回線に左右されません。

画面を1回タップすると、アドレスバーが消えて全画面になります。終了するときは、PCの黒い画面を閉じます。

「WindowsによってPCが保護されました」と出たら、「詳細情報」→「実行」を押してください。署名のないexeに出る表示です。

## 知っておくこと

- 初回だけネット接続が必要です。USB用のadbをGoogle、インターネット用のcloudflaredをCloudflareの公式配布元から `%LOCALAPPDATA%\rekordbox-now-playing` に取得します。
- インターネットで使うときは、[Cloudflareの一時的な公開URL](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/)を使います。URLを知っている人は誰でも、再生中の曲名・作曲者・ジャケットを見られます。URLは起動するたびに変わります。
- rekordboxのデータベースは読み取るだけで、書き込みません。
- 曲が切り替わるのは、rekordboxの再生履歴に載ったとき（再生開始から約1分後）です。
- 作曲者が空の曲は、アーティスト名を表示します。
- USBでつながらないときは、スマホのメーカーのUSBドライバーが必要な場合があります。

### すぐに切り替えたい場合

[rkbx_link](https://github.com/grufkork/rkbx_link) の設定で `file.enabled true` にし、`file.filename` に `now-playing.exe` と同じフォルダの `current_track.txt` を指定して、rkbx_linkを先に起動してください。マスターデッキの曲が表示されます。
