# 購読URL（スマホのカレンダー）の運用手順

対象：FG2 のサーバーを運用する人。仕様は「スケジュール・タスク・施設予約 仕様書」§9。

## 1. 反映

1. `docker compose up -d --build`（起動時に `migrate` が走り、表 `schedules_calendarfeedtoken` ができます）
2. nginx の設定を読み直します：`docker compose exec nginx nginx -t` で確かめてから、`docker compose restart nginx`

## 2. ログにトークンを残さない

購読URL（`/cal/<トークン>.ics`）は、URL を知っている人なら誰でも予定を読めます。次の設定を外さないでください。

| 場所 | 設定 |
| --- | --- |
| nginx | `nginx/nginx.conf` の `location ^~ /cal/`（80番・443番の両方）で `access_log off` と `error_log /dev/null crit` |
| Django（runserver を含む） | `config/settings.py` の `LOGGING` のフィルタ `feed_token`。パスを `/cal/[非表示]` に置き換えます |
| gunicorn | 起動の指定に `--access-logfile` を足さないでください（今は指定なし）。足した場合も、`config/wsgi.py` で同じフィルタをかけています |

- nginx の `/cal/` はエラーも記録しません。`/cal/` だけがつながらないときは、`docker compose logs web` を確かめてください。
- nginx の前に Cloudflare などを置いている場合、その側の記録には URL が残ることがあります。ログの転送や保存の設定を確かめてください。

## 3. URL が漏れたかもしれないとき

本人が「カレンダーを購読する」の画面で **URL を再発行**します。古い URL はすぐ使えなくなります。

退職の処理などで利用者を無効にすると、その人の URL は使えなくなります（404）。**同じ利用者を有効に戻すと、前の URL がまた使えます。** 戻すときは、本人に再発行してもらってください。
