"""
権利が不明確な画像（Tavily画像検索・TheSportsDB・報道サイト由来・出典なし）を使っている
公開記事の画像を、Wikimedia Commons / Pexels のライセンス明示画像に差し替える（2026-12-22 AdSense対策）。

- アイキャッチ: 元の英語トピック（processed.db）から image_fetcher.fetch_image() で取り直す
- 記事内の選手写真: 同じ選手の Wikimedia 写真に差し替え。見つからなければ図ごと外す
- 何度実行しても、差し替え済みの記事は飛ばす（途中で止まっても続きから再開できる）
- 結果は log/replace_images_YYYYMMDD.csv に追記

使い方:
  python replace_risky_images.py --ids 5873,5812   # 指定記事だけ（--force で安全な画像でも取り直す）
  python replace_risky_images.py --limit 20        # 先頭20本だけ
  python replace_risky_images.py                   # 全件
"""
import argparse
import base64
import csv
import os
import re
import sqlite3
import time
from datetime import datetime

import requests
import urllib3
from dotenv import load_dotenv

load_dotenv()
urllib3.disable_warnings()

import image_fetcher  # noqa: E402
from publisher import upload_media  # noqa: E402

BASE = os.environ["WP_URL"].rstrip("/")
VERIFY = os.environ.get("SSL_VERIFY", "true").lower() != "false"
AUTH = {
    "Authorization": "Basic " + base64.b64encode(
        f"{os.environ['WP_USERNAME']}:{os.environ['WP_APP_PASSWORD']}".encode()
    ).decode(),
    "User-Agent": "premier-blog-maintenance/1.0",
}
LOG_PATH = "log/replace_images.csv"

# キャプションがこれらに当たる画像は権利不明確として差し替える
SAFE_CAPTION_MARKERS = ("Wikimedia", "Pexels", "Generated with", "Premier Blog Original", "Cartoon filter")


def wp_get(path: str, **params):
    r = requests.get(BASE + path, headers=AUTH, params=params, timeout=60, verify=VERIFY)
    r.raise_for_status()
    return r


def wp_post(path: str, body: dict) -> dict:
    r = requests.post(BASE + path, headers=AUTH, json=body, timeout=90, verify=VERIFY)
    r.raise_for_status()
    return r.json()


def paged(path: str, **params) -> list[dict]:
    out, page = [], 1
    while True:
        r = wp_get(path, per_page=100, page=page, **params)
        out += r.json()
        if page >= int(r.headers.get("X-WP-TotalPages", 1)):
            return out
        page += 1


def is_risky_caption(caption_html: str) -> bool:
    cap = re.sub(r"<.*?>", "", caption_html or "").strip()
    return not any(m in cap for m in SAFE_CAPTION_MARKERS)


def load_media_index() -> tuple[dict[int, bool], dict[str, bool]]:
    """media_id → 危険か、URL（サイズ違い含む）→ 危険か"""
    by_id, by_url = {}, {}
    for m in paged("/wp-json/wp/v2/media", _fields="id,source_url,caption,media_details"):
        risky = is_risky_caption(m["caption"]["rendered"])
        by_id[m["id"]] = risky
        by_url[m["source_url"]] = risky
        for size in (m.get("media_details") or {}).get("sizes", {}).values():
            if size.get("source_url"):
                by_url[size["source_url"]] = risky
    return by_id, by_url


def english_topic(post_id: int) -> str | None:
    conn = sqlite3.connect("processed.db")
    try:
        for table, col in (("processed_topics", "topic_title"),
                           ("analyzed_matches", "match_title"),
                           ("previewed_matches", "match_title")):
            row = conn.execute(
                f"SELECT {col} FROM {table} WHERE wp_post_id=? ORDER BY id DESC LIMIT 1", (post_id,)
            ).fetchone()
            if row:
                return row[0]
    finally:
        conn.close()
    return None


_FIGURE_RE = re.compile(r"<figure\b[^>]*>\s*<img\b[^>]*\bsrc=\"([^\"]+)\"[^>]*\balt=\"([^\"]*)\"[^>]*>.*?</figure>", re.S)


def make_figure(src: str, name: str, attr: str) -> str:
    # publisher.insert_player_images と同じ見た目
    return (
        f'<figure style="float:right;margin:0 0 1.2em 1.8em;max-width:220px;text-align:center;">'
        f'<img src="{src}" alt="{name}" style="width:100%;height:auto;border-radius:6px;">'
        f'<figcaption style="font-size:0.78em;color:#888;margin-top:0.3em;">'
        f'{name}<br><span style="font-size:0.85em;">{attr}</span>'
        f'</figcaption></figure>'
    )


def fix_inline(content: str, by_url: dict[str, bool], session) -> tuple[str, int, int]:
    replaced = removed = 0

    def repl(m: re.Match) -> str:
        nonlocal replaced, removed
        src, name = m.group(1), m.group(2)
        if "premier-blog.com" not in src or not by_url.get(src, False):
            return m.group(0)
        img = image_fetcher._search_wikimedia_player(session, name) if name else None
        if img:
            content_bytes, filename, attribution = img
            up = upload_media(content_bytes, filename, attribution)
            if up:
                replaced += 1
                return make_figure(up[1], name, attribution)
        removed += 1
        return ""

    return _FIGURE_RE.sub(repl, content), replaced, removed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="--ids 指定時、安全な画像でもアイキャッチを取り直す")
    ap.add_argument("--sleep", type=float, default=30, help="記事ごとの待ち秒数（Wikimedia 429・Pexels 200回/時 対策）")
    args = ap.parse_args()

    print("[replace] メディア一覧を取得中...")
    by_id, by_url = load_media_index()
    print(f"[replace] メディア {len(by_id)} 件（危険 {sum(by_id.values())} 件）")

    if args.ids:
        posts = [wp_get(f"/wp-json/wp/v2/posts/{i}", context="edit",
                        _fields="id,title,featured_media,content,status").json()
                 for i in args.ids.split(",")]
    else:
        posts = paged("/wp-json/wp/v2/posts", status="publish", context="edit",
                      _fields="id,title,featured_media,content,status", orderby="date", order="desc")

    targets = []
    for p in posts:
        fm = p.get("featured_media") or 0
        featured_bad = fm == 0 or by_id.get(fm, True) or (args.force and args.ids)
        imgs = re.findall(r'<img\b[^>]*\bsrc="([^"]+)"', p["content"]["raw"])
        inline_bad = any("premier-blog.com" in u and by_url.get(u, False) for u in imgs)
        if featured_bad or inline_bad:
            targets.append((p, featured_bad, inline_bad))
    if args.limit:
        targets = targets[: args.limit]
    print(f"[replace] 対象 {len(targets)} 本")

    new_file = not os.path.exists(LOG_PATH)
    log = open(LOG_PATH, "a", encoding="utf-8-sig", newline="")
    w = csv.writer(log)
    if new_file:
        w.writerow(["time", "post_id", "title", "old_featured", "new_featured", "attribution",
                    "inline_replaced", "inline_removed", "topic_used", "result"])

    session = requests.Session()
    session.verify = VERIFY
    for n, (p, featured_bad, inline_bad) in enumerate(targets, 1):
        pid, title = p["id"], p["title"]["raw"]
        body, new_fm, attr, rep, rem, topic, result = {}, "", "", 0, 0, "", "ok"
        try:
            if featured_bad:
                topic = english_topic(pid) or title
                res = image_fetcher.fetch_image(topic, primary_topic=topic)
                if res:
                    up = upload_media(*res)
                    if up:
                        body["featured_media"] = up[0]
                        new_fm, attr = up[0], res[2]
                if "featured_media" not in body:
                    result = "featured_not_found"
            if inline_bad:
                new_content, rep, rem = fix_inline(p["content"]["raw"], by_url, session)
                if new_content != p["content"]["raw"]:
                    body["content"] = new_content
            if body:
                wp_post(f"/wp-json/wp/v2/posts/{pid}", body)
        except Exception as e:
            result = f"error: {e}"[:200]
        w.writerow([datetime.now().isoformat(timespec="seconds"), pid, title, p.get("featured_media"),
                    new_fm, attr, rep, rem, topic[:120], result])
        log.flush()
        print(f"[replace] {n}/{len(targets)} id={pid} featured={new_fm or '-'} inline +{rep}/-{rem} {result} | {title[:40]}")
        # 画像が見つからない＝回数制限の可能性が高いので長めに待つ
        time.sleep(args.sleep + (120 if result == "featured_not_found" else 0))
    log.close()


if __name__ == "__main__":
    main()
