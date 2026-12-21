#!/usr/bin/env python3
"""各製品の「製品ページ」（メーカー公式などのオリジナルソース）のURLを埋める。

index.html の RAW 9列目（o）に保存する。特集記事の中で製品見出しの直後にあるリンクを拾い、
アフィリエイトの転送リンク（shop.gizmodo.com/go、px.a8.net など）は転送先まで追って最終URLにする。
メーカー公式らしいリンクを優先し、なければ通販サイトのリンクを使う。

  python scripts/fill_links.py          # o が空の製品だけ埋める（週次更新で使用）
  python scripts/fill_links.py --all    # 全製品を取り直す
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_map as um  # noqa: E402

ROOT = um.ROOT
GIZMODO_LINKS = ROOT / "data" / "gizmodo_links.tsv"
REPORT = um.REPORT

SOCIAL = ("twitter.com", "x.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be", "line.me",
          "pinterest.", "hatena.ne.jp", "threads.net", "tiktok.com", "feedly.com", "linkedin.com",
          "doubleclick.net", "googlesyndication", "google.com/maps", "flipboard.com", "reddit.com",
          "wikipedia.org", "gravatar.com", "wp.com", "google.com", "google.co.jp", "apple.com/jp/app-store",
          "b.hatena", "getpocket", "note.com/intent", "outbrain.com", "taboola.com", "logly.co.jp",
          "popin.cc", "microad", "ad-stir", "adingo", "i-mobile")
SHOPS = ("amazon.", "amzn.", "rakuten.", "shopping.yahoo", "store.shopping.yahoo", "bestbuy.com", "walmart.com",
         "target.com", "ebay.", "kakaku.com", "yodobashi.com", "biccamera.com", "costco", "bhphotovideo",
         "aliexpress", "mercari", "qoo10")
REDIRECTORS = ("shop.gizmodo.com/go", "px.a8.net", "hb.afl.rakuten", "valuecommerce", "af.moshimo.com",
               "amzn.to", "linksynergy", "skimresources", "howl.me", "bit.ly", "t.co/", "a.r10.to",
               "c.affitch", "click.", "redirect", "/go/", "afi-b.com", "accesstrade", "rentracks", "felmat")
ARTICLE_HOSTS = ("digital-style.jp", "ryuforest.com", "esquire.com", "gizmodo.com", "phileweb.com",
                 "magazine.makuake.com", "hearstapps", "hearst")
UA = {"User-Agent": um.UA, "Accept-Language": "ja,en;q=0.8"}

# 見出しの直後（次の同レベル見出しまで）にあるリンクを集める
HEADING_LINKS_JS = r"""
els => els.map(h => {
  const lv = n => /^H[1-6]$/.test(n.tagName) ? +n.tagName[1] : 9;
  const L = lv(h);
  const links = [...h.querySelectorAll('a[href]')].map(a => a.href);
  let n = h.nextElementSibling, steps = 0;
  while (n && steps < 40) {
    if (lv(n) <= L) break;
    const inner = [...n.querySelectorAll('h1,h2,h3,h4,h5')].find(x => lv(x) <= L);
    const as = [...n.querySelectorAll('a[href]')];
    if (n.tagName === 'A') as.push(n);
    for (const a of as) {
      if (inner && (inner.compareDocumentPosition(a) & Node.DOCUMENT_POSITION_FOLLOWING)) break;
      links.push(a.href);
    }
    if (inner) break;
    n = n.nextElementSibling; steps++;
  }
  if (!links.length) {
    const c = h.closest('li,article,section,div');
    if (c) { const as = [...c.querySelectorAll('a[href]')]; if (as.length <= 8) links.push(...as.map(a => a.href)); }
  }
  return [h.innerText, links];
})
"""


def host(url: str) -> str:
    return urlparse(url).netloc.lower()


def usable(url: str) -> bool:
    if not url.startswith("http"):
        return False
    h = host(url)
    if any(a in h for a in ARTICLE_HOSTS) and "shop.gizmodo.com" not in h:
        return False
    if any(s in url for s in SOCIAL):
        return False
    return not re.search(r"\.(jpe?g|png|gif|webp|svg)(\?|$)", url, re.I)


_cache: dict[str, str] = {}
BROWSER_PAGE = None  # main() で Playwright のページを入れる（requests で追えない転送用）


def resolve(url: str) -> str:
    """転送リンクを最終URLまで追う。追えなければ元のURLを返す。"""
    if url in _cache:
        return _cache[url]
    out = url
    q = parse_qs(urlparse(url).query)
    for key in ("url", "u", "murl", "pc", "vc_url"):  # もしも・バリューコマース等は転送先がクエリにある
        if key in q and q[key][0].startswith("http") and any(r in url for r in REDIRECTORS):
            out = q[key][0]
            break
    else:
        if any(r in url for r in REDIRECTORS):
            try:
                resp = requests.get(url, headers=UA, timeout=20, allow_redirects=True)
                out = resp.url
                m = re.search(r'(?:http-equiv=["\']refresh["\'][^>]*url=|location(?:\.href)?\s*=\s*["\'])(https?://[^"\'>\s]+)',
                              resp.text[:5000], re.I)
                if host(out) == host(url) and m:
                    out = m.group(1)
            except Exception as e:
                print(f"  転送を追えませんでした {url}: {e}", file=sys.stderr)
            if host(out) == host(url) and BROWSER_PAGE is not None:  # ブラウザで開いて転送先を見る
                try:
                    BROWSER_PAGE.goto(url, wait_until="domcontentloaded", timeout=30000)
                    BROWSER_PAGE.wait_for_timeout(4000)
                    out = BROWSER_PAGE.url
                except Exception as e:
                    out = BROWSER_PAGE.url if BROWSER_PAGE.url.startswith("http") else url
                    print(f"  ブラウザでも転送を追えませんでした {url}: {e}", file=sys.stderr)
                if host(out) == host(url):
                    out = url
    _cache[url] = out
    return out


def pick(links: list[str]) -> str:
    cands = []
    for l in links:
        if usable(l) and l not in cands:
            cands.append(l)
    resolved = []
    for l in cands[:6]:
        r = resolve(l)
        if usable(r) or any(s in host(r) for s in SHOPS):
            resolved.append(r)
    official = [r for r in resolved if not any(s in host(r) for s in SHOPS) and not any(x in r for x in REDIRECTORS)]
    if official:
        return official[0]
    return resolved[0] if resolved else ""


def main(all_rows: bool):
    from playwright.sync_api import sync_playwright

    rules = um.json.loads(um.RULES.read_text(encoding="utf-8"))
    html, src, rows, _, _ = um.load_index()
    for r in rows:
        while len(r) < 9:
            r.append("")
    todo = [r for r in rows if all_rows or not r[8]]
    filled, failed = [], []
    done: set[int] = set()

    def need(key):
        return [r for r in todo if r[5] == key]

    def assign(r, url):
        if url and id(r) not in done:
            r[8] = url
            done.add(id(r))
            filled.append(r)

    # Makuake: プロジェクトページそのものがオリジナル
    for r in need("M"):
        if r[6]:
            assign(r, um.MAKUAKE_BASE + r[6])

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(user_agent=um.UA, locale="ja-JP", viewport={"width": 1280, "height": 2000})
        global BROWSER_PAGE
        BROWSER_PAGE = ctx.new_page()
        # Gizmodo: Actions から読めないので手動で取ったリンク一覧を使う
        giz = []
        if GIZMODO_LINKS.exists():
            for line in GIZMODO_LINKS.read_text(encoding="utf-8").splitlines():
                if line and not line.startswith("#") and "\t" in line:
                    n, url = line.split("\t", 1)
                    giz.append((n, url.strip()))
        idx = {um.norm(r[0]): r for r in need("G")}
        for n, url in giz:
            r = um.match_existing({"name": n, "href": ""}, idx, rules["aliases"])
            if r:
                assign(r, pick([url]))

        for key, conf in rules["sources"].items():
            mine = need(key)
            if not mine or key in ("G", "M"):
                continue
            page = ctx.new_page()
            try:
                if conf["mode"] == "headings":
                    page.goto(src[key]["url"], wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(3000)
                    for _ in range(6):
                        page.mouse.wheel(0, 4000)
                        page.wait_for_timeout(400)
                    pairs = page.eval_on_selector_all(conf["selector"], HEADING_LINKS_JS)
                    idx = {um.norm(r[0]): r for r in mine}
                    for text, links in pairs:
                        name = re.sub(r"\s*[（(][^）)]*[）)]\s*$", "",
                                      um.clean_title(re.split(r"\s*[|｜]\s*", (text or "").split("\n")[0])[0]))
                        r = um.match_existing({"name": name, "href": ""}, idx, rules["aliases"])
                        if not r:  # 型番だけの既存名（MH40 など）は見出し全体に含まれるかで照合
                            ht = um.norm(text or "")
                            r = next((x for k, x in idx.items() if len(k) >= 3 and id(x) not in done and k in ht), None)
                        if r and id(r) not in done:
                            assign(r, pick(links))
                else:  # ニュース記事（Phile-web）: 各記事ページの本文から外部リンクを拾う
                    for r in mine:
                        if not r[6]:
                            continue
                        page.goto(um.PHILEWEB_BASE + r[6], wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(1500)
                        links = page.eval_on_selector_all(
                            "article a[href], .entry-content a[href], .post-content a[href], main a[href]",
                            "els => els.map(a => a.href)")
                        assign(r, pick(links))
            except Exception as e:
                print(f"[{key}] リンク取得失敗: {e}", file=sys.stderr)
            finally:
                page.close()
        browser.close()

    # 同じ記事内で重複登録された製品（「MH40」と「Master&Dynamic MH40」など）は相手のリンクを共有
    for r in todo:
        if id(r) in done:
            continue
        nr = um.norm(r[0])
        twin = next((x for x in filled if x[5] == r[5] and len(nr) >= 3
                     and (nr in um.norm(x[0]) or um.norm(x[0]) in nr)), None)
        if twin:
            assign(r, twin[8])

    failed = [r for r in todo if id(r) not in done]
    um.save_index(html, rows)
    lines = ["", f"### 製品ページのリンク（{len(filled)}件を設定、{len(failed)}件は見つからず{'前回のまま' if all_rows else '出典記事のまま'}）", ""]
    lines += [f"- [{r[5]}] {r[0]} → {r[8]}" for r in filled[:300]]
    if failed:
        lines += ["", "<details><summary>リンクが見つからなかった製品</summary>", ""]
        lines += [f"- [{r[5]}] {r[0]}" for r in failed] + ["", "</details>"]
    text = "\n".join(lines) + "\n"
    with REPORT.open("a", encoding="utf-8") as f:
        f.write(text)
    print(text)


if __name__ == "__main__":
    main("--all" in sys.argv)
