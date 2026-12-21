#!/usr/bin/env python3
"""日米ガジェットマップの週次更新（ルールベース、AI不使用）。

1. index.html の SRC（情報源）と RAW（製品データ）を読む
2. 各情報源のページを Playwright で取得し、見出しやリンクから製品候補を抜き出す
3. 既存製品と名寄せ。新製品は data/rules.json のキーワードで分類し、
   分類できたものだけを RAW に追加、できないものはレポートに「要確認」として出す
4. index.html を書き換え、PR 本文用のレポートを update-report.md に書く

既存の製品は削除しない（今週見つからなかったものはレポートに一覧を出すだけ）。
取得に失敗した情報源は前回のデータをそのまま残す。
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
RULES = ROOT / "data" / "rules.json"
REPORT = ROOT / "update-report.md"
DEBUG_DIR = ROOT / "debug"
JST = timezone(timedelta(hours=9))
MAKUAKE_BASE = "https://www.makuake.com/project/"
PHILEWEB_BASE = "https://gadget.phileweb.com/"
MAX_NEW_PER_SOURCE = 15  # 抽出ミスで大量追加されるのを防ぐ上限
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------- index.html の読み書き ----------
def load_index():
    html = INDEX.read_text(encoding="utf-8")
    src = {}
    m = re.search(r"const SRC=\{(.*?)\};", html, re.S)
    for k, title, url, region in re.findall(r'(\w+):\["([^"]*)","([^"]*)","([oj])"\]', m.group(1)):
        src[k] = {"title": title, "url": url, "region": region}
    raw = re.search(r"const RAW=`(.*?)`;", html, re.S).group(1)
    rows = [(line.split("|") + [""] * 9)[:9] for line in raw.split("\n") if line.strip()]
    genres = re.findall(r'\["(\w+)","[^"]*","[^"]*"\]', re.search(r"const GEN=\[(.*?)\];", html, re.S).group(1))
    tags = json.loads(re.search(r"const TAGS=(\[.*?\]);", html).group(1))
    return html, src, rows, genres, tags


def save_index(html: str, rows: list[list[str]]):
    body = "\n".join("|".join(r) for r in rows)
    new = re.sub(r"const RAW=`.*?`;", lambda _: "const RAW=`" + body + "`;", html, count=1, flags=re.S)
    INDEX.write_text(new, encoding="utf-8")
    return new != html


# ---------- 文字列処理 ----------
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"[（(\[【].*?[）)\]】]", "", s)
    return re.sub(r"[\s\-_・,.:：/／!！?？'\"“”‘’®™]", "", s)


def kw_hit(text: str, kw: str) -> bool:
    if re.fullmatch(r"[A-Za-z0-9 +\-.]+", kw):
        return re.search(r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])", text, re.I) is not None
    return kw.lower() in text.lower()


def clean_title(t: str) -> str:
    t = unicodedata.normalize("NFKC", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(第?\d+(位|\.|、|\)|:)\s*|No\.\s*\d+\s*|[①-⑳]\s*)", "", t)
    t = re.sub(r"^【[^】]*】\s*", "", t)
    return t.strip(" 　-–—:：|")


PRODUCT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+\-.]*(?:\s+[A-Za-z0-9+\-.()]+){0,5}")


def name_from_headline(t: str, makers: list[str]) -> str:
    """ニュース見出しやキャッチコピーから製品名らしい部分を取り出す。見つからなければ空文字。

    1) 「」『』で囲まれた語  2) 大文字小文字が混ざる/数字を含む英数字の並び（例: Rainy75 V2, xTool C1）
    """
    t = clean_title(t)
    for q in re.findall(r"[「『]([^」』]{2,40})[」』]", t):
        if re.search(r"[A-Za-z0-9]", q) or (len(q) <= 10 and re.search(r"[ァ-ヶ]", q)):
            return q.strip()
    best = ""
    for m in PRODUCT_RE.finditer(t):
        cand = m.group(0).strip(" .-()")
        first = cand.split()[0]
        if len(cand) < 3 or (first.isupper() and len(first) <= 5 and " " not in cand):
            continue  # AI, LED, NAND, RED のような略語だけのものは除外
        if not (re.search(r"\d", cand) or re.search(r"[a-z][A-Z]|[A-Z][a-z]", cand) or " " in cand):
            continue
        if len(cand) > len(best):
            best = cand
    return best


# ---------- 取得と抽出 ----------
def fetch_all(src: dict, rules: dict):
    from playwright.sync_api import sync_playwright

    results = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent=UA, locale="ja-JP", viewport={"width": 1280, "height": 2000})
        for key, info in src.items():
            conf = rules["sources"].get(key)
            if not conf:
                continue
            page = ctx.new_page()
            try:
                page.goto(info["url"], wait_until="domcontentloaded", timeout=45000)
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
                for _ in range(6):  # 遅延読み込み対策でスクロール
                    page.mouse.wheel(0, 4000)
                    page.wait_for_timeout(500)
                if conf["mode"] == "headings":
                    items = page.eval_on_selector_all(conf["selector"], "els => els.map(e => [e.innerText, ''])")
                else:
                    items = page.eval_on_selector_all("a[href]", "els => els.map(e => [e.innerText, e.href])")
                    pat = re.compile(conf["link_pattern"])
                    items = [(t, h) for t, h in items if pat.search(h)]
                DEBUG_DIR.mkdir(exist_ok=True)
                (DEBUG_DIR / f"{key}.txt").write_text(
                    f"status ok\nurl {page.url}\ntitle {page.title()}\n\n" + "\n".join(f"{t!r}\t{h}" for t, h in items) + "\n",
                    encoding="utf-8")
                results[key] = items
            except Exception as e:  # 取得失敗は据え置き
                print(f"[{key}] 取得失敗: {e}", file=sys.stderr)
                results[key] = None
            finally:
                page.close()
        browser.close()
    return results


def candidates(key: str, items, conf: dict, rules: dict, makers: list[str]):
    seen, out = set(), []
    stop_at = re.compile(conf["stop_at"]) if conf.get("stop_at") else None
    for text, href in items:
        text = (text or "").strip()
        if stop_at and stop_at.search(text):
            break
        if not text or len(text) > 120:
            continue
        first_line = text.split("\n")[0]
        if any(sw.lower() in first_line.lower() for sw in rules["stopwords"]):
            continue
        if conf["mode"] == "headings":
            if re.search(r"\d+選\s*$", first_line):
                continue
            headline = first_line
            first_line = re.split(r"\s*[|｜]\s*", first_line)[0]
            name = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "", clean_title(first_line))
            if len(name) < 2 or len(name) > 60:
                continue
        else:
            headline = clean_title(first_line)
            name = name_from_headline(headline, makers)
            if not name:
                name = headline[:40]
                href = href + "#noname"
        n = norm(name)
        if not n or n in seen:
            continue
        seen.add(n)
        out.append({"name": name, "headline": headline, "href": href})
        if conf.get("max_items") and len(out) >= conf["max_items"]:
            break
    return out


# ---------- 分類 ----------
def classify(c: dict, rules: dict, makers: list[str], tags_allowed: list[str]):
    text = c["name"] + " " + c["headline"]
    key = genre = None
    for k in rules["keys"]:
        if any(kw_hit(text, kw) for kw in k["keywords"]):
            key, genre = k["key"], k["genre"]
            break
    tags = [t for t, kws in rules["tags"].items() if t in tags_allowed and any(kw_hit(text, kw) for kw in kws)]
    maker = next((m for m in sorted(makers, key=len, reverse=True) if len(m) >= 2 and kw_hit(text, m)), "")
    return key, genre, tags, maker


def slug(url: str) -> str:
    m = re.search(r"(?:/project/|/)(post-\d+|[^/]+)/?$", url or "")
    return m.group(1).lower() if m else ""


def match_existing(c: dict, index: dict, aliases: dict, urls: dict | None = None):
    if urls and c["href"] and slug(c["href"]) in urls:
        return urls[slug(c["href"])]
    name = aliases.get(c["name"], c["name"])
    n = norm(name)
    if n in index:
        return index[n]
    words = frozenset(unicodedata.normalize("NFKC", name).lower().split())
    if len(words) >= 2:  # 語順違い（Meta Ray-Ban / Ray-Ban Meta）
        for row in index.values():
            if frozenset(unicodedata.normalize("NFKC", row[0]).lower().split()) == words:
                return row
    if len(n) >= 6:
        for en, row in index.items():
            if len(en) >= 6 and (en in n or n in en):
                return row
    return None


def main():
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    html, src, rows, genres, tags_allowed = load_index()
    makers = sorted({r[1] for r in rows if r[1]})
    fetched = fetch_all(src, rules)

    added, review, failed, missing, ok = [], [], [], [], []
    for key, conf in rules["sources"].items():
        items = fetched.get(key)
        mine = [r for r in rows if r[5] == key]
        if items is None:
            failed.append((key, "ページを取得できませんでした"))
            continue
        cands = candidates(key, items, conf, rules, makers)
        if len(cands) < 3:
            failed.append((key, f"製品候補が{len(cands)}件しか見つからず、抽出ルールが合っていない可能性があります"))
            continue
        index = {norm(r[0]): r for r in mine}
        urls = {slug(r[6]): r for r in mine if r[6]}
        any_index = {norm(r[0]): r for r in rows}
        matched = set()
        new_here = 0
        for c in cands:
            hit = match_existing(c, index, rules["aliases"], urls)
            if hit:
                matched.add(id(hit))
                continue
            k, g, t, maker = classify(c, rules, makers, tags_allowed)
            other = match_existing(c, any_index, rules["aliases"])  # 他メディアの既存製品に寄せる
            if other:
                k, g, t, maker, name = other[7], other[2], other[4].split(",") if other[4] else [], other[1], other[0]
            elif conf.get("add_only_known"):
                review.append((key, c))  # ニュース系は既存製品と一致したものだけ追加
                continue
            else:
                name = c["name"]
            if c["href"].endswith("#noname"):
                c["href"] = c["href"][:-7]
                review.append((key, c))
                continue
            if not k or g not in genres or new_here >= MAX_NEW_PER_SOURCE:
                review.append((key, c))
                continue
            url = c["href"] or ""
            if key == "M":
                url = url.split("/project/", 1)[-1]
            elif key == "P":
                url = url.replace("https://gadget.phileweb.com/", "")
            feature = c["headline"] if c["headline"] != name else ""
            row = [name, maker, g, feature[:60].replace("|", "／"), ",".join(t), key, url if key in ("M", "P") else "", k, ""]
            rows.append(row)
            index[norm(name)] = row
            added.append((key, row))
            new_here += 1
        ok.append((key, len(cands), new_here))
        missing += [(key, r[0]) for r in mine if id(r) not in matched]

    changed = save_index(html, rows)
    write_report(src, added, review, failed, missing, ok)
    print(f"added={len(added)} review={len(review)} failed={len(failed)} changed={changed}")


def write_report(src, added, review, failed, missing, ok):
    today = datetime.now(JST).strftime("%Y-%m-%d")
    L = [f"## 日米ガジェットマップ 週次更新（{today}）", "",
         "ルールベースの自動更新です（AI不使用）。マージ前に下の「要確認」と追加分をざっと確認してください。", ""]
    L += ["### 取得結果", "", "| 情報源 | 候補数 | 追加 |", "|---|---|---|"]
    L += [f"| {src[k]['title']} | {n} | {a} |" for k, n, a in ok]
    for k, why in failed:
        L.append(f"| {src[k]['title']} | ⚠️ 据え置き | {why} |")
    L += ["", f"### 追加した製品（{len(added)}件）", ""]
    L += [f"- [{k}] {r[0]}（{r[1] or 'メーカー不明'}）→ {r[7]} / タグ: {r[4] or 'なし'}" for k, r in added] or ["- なし"]
    L += ["", f"### 要確認：分類できず追加しなかった候補（{len(review)}件）", "",
          "製品なら `data/rules.json` の keys にキーワードを足すか、index.html の RAW に1行追加してください。製品でなければ stopwords に足すと次回から出ません。", ""]
    L += [f"- [{k}] {c['name']} ／ {c['headline']} {c['href']}" for k, c in review[:80]] or ["- なし"]
    L += ["", f"<details><summary>今週の取得で見つからなかった既存製品（{len(missing)}件、削除はしていません）</summary>", ""]
    L += [f"- [{k}] {n}" for k, n in missing] + ["", "</details>", ""]
    L += ["「海外のみ」になった新製品はページ上で「未調査」と表示されます。日本での発売状況が分かったら index.html の WHY に追記してください。"]
    REPORT.write_text("\n".join(L) + "\n", encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
