#!/usr/bin/env python3
"""Crypto & Web3 Daily Rank Top 50 — standalone generator.

Pulls candidate repositories from the GitHub Search API by topic, keeps a
daily star snapshot, ranks by 24-hour star growth, and regenerates the
README (zh/en), the daily archive, and the GitHub Pages site under docs/.

Standard library only. Pillow is optional (OG image); everything else works
without it. Run by GitHub Actions daily at 08:00 Asia/Shanghai.
"""
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

CST = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
GUIDE_URL = "https://github.com/store-app-app/crypto-beginners-guide"
SITE_URL = "https://store-app-app.github.io/crypto-daily-rank/"
REPO_URL = "https://github.com/store-app-app/crypto-daily-rank"
TOPICS = ["web3", "crypto", "defi", "blockchain", "solana", "ethereum",
          "bitcoin", "cryptocurrency", "trading-bot", "wallet"]
TOP_N = 50
SNAPSHOT_KEEP_DAYS = 40

# Category rules, checked in order; first match wins.
CATEGORY_RULES = [
    ({"wallet", "hardware-wallet", "multisig", "account-abstraction"},
     "钱包", "Wallet"),
    ({"trading-bot", "trading", "exchange", "arbitrage", "market-making",
      "cex", "orderbook"}, "交易工具", "Trading Tools"),
    ({"defi", "dex", "lending", "yield", "staking", "amm", "swap",
      "liquidity", "perpetuals", "derivatives"}, "DeFi", "DeFi"),
    ({"solana", "ethereum", "bitcoin", "blockchain", "layer-2", "l2",
      "rollup", "evm", "cosmos", "polkadot", "sui", "aptos", "near",
      "avalanche", "polygon", "arbitrum", "optimism", "base"},
     "公链生态", "Chain Ecosystems"),
]


def categorize(topics):
    t = {x.lower() for x in (topics or [])}
    for keys, zh, en in CATEGORY_RULES:
        if t & keys:
            return zh, en
    return "其他", "Other"


# ---------------------------------------------------------------- fetch ----

def http_get_json(url, token=None):
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": "crypto-daily-rank"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_candidates(today):
    """Search each topic; return deduped normalized candidate dicts."""
    token = os.environ.get("GITHUB_TOKEN") or None
    pushed_since = (today - timedelta(days=90)).isoformat()
    seen, out, failures = set(), [], 0
    for topic in TOPICS:
        q = f"topic:{topic} stars:>100 pushed:>{pushed_since}"
        url = ("https://api.github.com/search/repositories?q="
               + urllib.parse.quote(q)
               + "&sort=stars&order=desc&per_page=100")
        try:
            data = http_get_json(url, token)
        except Exception as e:
            failures += 1
            print(f"warn: topic {topic} failed: {e}", file=sys.stderr)
            continue
        for it in data.get("items", []):
            name = it.get("full_name")
            if not name or name in seen or it.get("fork") or it.get("archived"):
                continue
            seen.add(name)
            out.append(normalize(it))
    if failures == len(TOPICS) or not out:
        raise RuntimeError("all GitHub searches failed; keeping old files")
    return out


def normalize(it):
    topics = it.get("topics") or []
    cat_zh, cat_en = categorize(topics)
    return {
        "full_name": it["full_name"],
        "html_url": it.get("html_url") or f"https://github.com/{it['full_name']}",
        "stars": int(it.get("stargazers_count") or it.get("stars") or 0),
        "language": it.get("language") or "—",
        "description": (it.get("description") or "").strip(),
        "topics": topics,
        "cat_zh": cat_zh,
        "cat_en": cat_en,
    }


# -------------------------------------------------------------- ranking ----

def build_ranking(candidates, snapshots, today):
    """Return (top50, seed_mode, growth_days).

    seed_mode: no prior snapshot -> sort by total stars.
    Otherwise sort by growth desc (ties: total stars), with projects that
    were not in the prior pool placed after, by total stars.
    """
    prior_dates = sorted(d for d in snapshots if d < today.isoformat())
    if not prior_dates:
        ranked = sorted(candidates, key=lambda c: -c["stars"])
        for c in ranked:
            c["growth"] = None
        return ranked[:TOP_N], True, 0
    prior_date = prior_dates[-1]
    prior = snapshots[prior_date]
    growth_days = (today - date.fromisoformat(prior_date)).days
    for c in candidates:
        prev = prior.get(c["full_name"])
        c["growth"] = None if prev is None else c["stars"] - int(prev)
    with_growth = sorted((c for c in candidates if c["growth"] is not None),
                         key=lambda c: (-c["growth"], -c["stars"]))
    without = sorted((c for c in candidates if c["growth"] is None),
                     key=lambda c: -c["stars"])
    return (with_growth + without)[:TOP_N], False, growth_days


def update_snapshots(snapshots, candidates, today):
    snapshots[today.isoformat()] = {c["full_name"]: c["stars"]
                                    for c in candidates}
    cutoff = (today - timedelta(days=SNAPSHOT_KEEP_DAYS)).isoformat()
    return {d: v for d, v in snapshots.items() if d >= cutoff}


# ----------------------------------------------------------- translation ----

def translate_zh(text, cache):
    """Best-effort zh translation via the free Google endpoint, cached."""
    if not text or re.search(r"[一-鿿]", text):
        return text, True
    if text in cache:
        return cache[text], True
    if os.environ.get("RANK_SKIP_TRANSLATE") == "1":
        return text, False
    try:
        url = ("https://translate.googleapis.com/translate_a/single"
               "?client=gtx&sl=auto&tl=zh-CN&dt=t&q="
               + urllib.parse.quote(text))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
        zh = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
        if zh:
            cache[text] = zh
            return zh, True
    except Exception as e:
        print(f"warn: translate failed: {e}", file=sys.stderr)
    return text, False


# -------------------------------------------------------------- rendering ----

def md_escape(text):
    return (text.replace("\\", "\\\\").replace("|", "\\|")
            .replace("`", "'").replace("\n", " ").replace("\r", " ")
            .strip())


def growth_str(c, seed_mode):
    if seed_mode or c.get("growth") is None:
        return "—"
    g = c["growth"]
    return f"+{g:,}" if g > 0 else f"{g:,}"


def render_table(ranked, seed_mode, lang, desc_map):
    if lang == "zh":
        head = "| 名次 | 项目 | 今日涨幅 | 总 Star | 语言 | 分类 | 描述 |"
    else:
        head = "| # | Project | Growth | Total Stars | Language | Category | Description |"
    lines = [head, "| ---: | --- | ---: | ---: | --- | --- | --- |"]
    for i, c in enumerate(ranked, 1):
        desc = md_escape(desc_map.get(c["full_name"], c["description"]))
        if len(desc) > 90:
            desc = desc[:90] + "…"
        cat = c["cat_zh"] if lang == "zh" else c["cat_en"]
        lines.append(
            f"| {i} | [{c['full_name']}]({c['html_url']}) "
            f"| {growth_str(c, seed_mode)} | {c['stars']:,} "
            f"| {md_escape(str(c['language']))} | {cat} | {desc} |")
    return "\n".join(lines)


def render_readme(ranked, today, seed_mode, growth_days, lang, desc_map,
                  untranslated):
    d = today.isoformat()
    table = render_table(ranked, seed_mode, lang, desc_map)
    if lang == "zh":
        note = ("首期按总 Star 排序，明日起为 24 小时涨幅。"
                if seed_mode else
                f"按最近 {growth_days * 24} 小时 Star 涨幅排序；"
                "昨日不在候选池的项目涨幅显示 —，排在有涨幅项目之后。")
        untr = ("\n> 部分项目描述暂未翻译，保留英文原文。\n"
                if untranslated else "")
        return f"""<div align="center">

# 币圈 & Web3 每日飙升榜

**GitHub 上涨得最快的加密货币与 Web3 开源项目，每天 08:00 更新 Top 50**

![Daily](https://img.shields.io/badge/更新-每天%2008%3A00-d4af37)
![Top50](https://img.shields.io/badge/榜单-Top%2050-0d1117)
![Web3](https://img.shields.io/badge/领域-币圈%20%26%20Web3-1f6feb)

[🌐 English](README.en.md) | 简体中文 · [📊 在线榜单]({SITE_URL}) · [🗂 历史归档]({SITE_URL}archive.html)

</div>

> 更新日期：{d}（北京时间）｜ {note}

{table}
{untr}
---

新手先看[加密货币入门指南]({GUIDE_URL})，从注册、KYC 到第一笔交易一页走完。

<details>
<summary>榜单口径说明</summary>

- 候选池：GitHub Search 按 web3 / crypto / defi / blockchain / solana /
  ethereum / bitcoin / cryptocurrency / trading-bot / wallet 十个主题抓取，
  要求 Star > 100 且近 90 天有推送，去重并排除 fork 与已归档仓库。
- 涨幅：脚本每天保存候选池 Star 快照，涨幅为今日与昨日快照之差；
  首期无昨日快照，按总 Star 排序并在榜首标注。
- 分类：按仓库 topics 归入 DeFi / 钱包 / 交易工具 / 公链生态 / 其他。
- 描述：中文榜尝试机器翻译并缓存，失败时保留英文原文。
- 本榜只反映 GitHub Star 变化，不构成任何投资建议。

</details>
"""
    note = ("First edition ranked by total stars; from tomorrow, ranked by "
            "24-hour star growth." if seed_mode else
            f"Ranked by star growth over the last {growth_days * 24} hours; "
            "projects new to the pool show — and rank after growers.")
    return f"""<div align="center">

# Crypto & Web3 Daily Rising Rank

**The fastest-rising crypto and Web3 open-source projects on GitHub — Top 50, updated daily at 08:00 (UTC+8)**

![Daily](https://img.shields.io/badge/updated-daily%2008%3A00%20UTC%2B8-d4af37)
![Top50](https://img.shields.io/badge/rank-Top%2050-0d1117)
![Web3](https://img.shields.io/badge/field-Crypto%20%26%20Web3-1f6feb)

English | [🌐 简体中文](README.md) · [📊 Live rank]({SITE_URL}) · [🗂 Archive]({SITE_URL}archive.html)

</div>

> Date: {d} (Asia/Shanghai) | {note}

{table}

---

New to crypto? Start with the [Crypto Beginners Guide]({GUIDE_URL}) — sign-up, KYC, and your first trade on one page.

<details>
<summary>Methodology</summary>

- Pool: GitHub Search across ten topics (web3, crypto, defi, blockchain,
  solana, ethereum, bitcoin, cryptocurrency, trading-bot, wallet),
  stars > 100, pushed within 90 days, deduplicated, forks and archived
  repositories excluded.
- Growth: daily star snapshots of the whole pool; growth is today minus
  yesterday. The first edition has no prior snapshot and ranks by total
  stars, labelled as such.
- Categories come from repository topics: DeFi / Wallet / Trading Tools /
  Chain Ecosystems / Other.
- This rank reflects GitHub star movement only. Not investment advice.

</details>
"""


def render_archive_md(ranked, today, seed_mode, growth_days, desc_map):
    d = today.isoformat()
    note = ("首期按总 Star 排序。" if seed_mode
            else f"按最近 {growth_days * 24} 小时 Star 涨幅排序。")
    return (f"# 币圈 & Web3 每日飙升榜 · {d}\n\n"
            f"> {note} [返回仓库]({REPO_URL}) · "
            f"[加密货币入门指南]({GUIDE_URL})\n\n"
            + render_table(ranked, seed_mode, "zh", desc_map) + "\n")


CSS = """
*{box-sizing:border-box}body{margin:0;background:#0d1117;color:#e6edf3;
font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:32px 20px 56px}
h1{font-size:34px;margin:8px 0 6px}h1 .gold{color:#d4af37}
.sub{color:#8b949e;margin:0 0 8px}.date{color:#d4af37;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));
gap:14px;margin:24px 0}
.card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:16px}
.card .rank{color:#d4af37;font-weight:700;font-size:20px}
.card a{color:#e6edf3;text-decoration:none;font-weight:600;word-break:break-all}
.card a:hover{color:#d4af37}.meta{color:#8b949e;font-size:13px;margin:8px 0}
.growth{color:#3fb950;font-weight:700}.desc{color:#c9d1d9;font-size:14px;
line-height:1.55;margin:0}
.row{display:flex;gap:14px;align-items:baseline;padding:9px 4px;
border-bottom:1px solid #21262d;font-size:14px}
.row .n{color:#d4af37;width:34px;text-align:right;font-weight:700}
.row a{color:#e6edf3;text-decoration:none;font-weight:600}
.row .m{color:#8b949e;margin-left:auto;white-space:nowrap}
footer{margin-top:40px;color:#8b949e;font-size:14px;line-height:1.8}
footer a{color:#d4af37}
"""


def render_index(ranked, today, seed_mode, growth_days, desc_map):
    d = today.isoformat()
    note = ("首期按总 Star 排序，明日起为 24 小时涨幅" if seed_mode
            else f"按最近 {growth_days * 24} 小时 Star 涨幅排序")
    cards, rows = [], []
    for i, c in enumerate(ranked, 1):
        desc = html.escape(desc_map.get(c["full_name"], c["description"]))
        if len(desc) > 140:
            desc = desc[:140] + "…"
        g = growth_str(c, seed_mode)
        if i <= 20:
            cards.append(
                f'<div class="card"><span class="rank">#{i}</span> '
                f'<a href="{html.escape(c["html_url"])}">{html.escape(c["full_name"])}</a>'
                f'<div class="meta"><span class="growth">{g}</span> · '
                f'★ {c["stars"]:,} · {html.escape(str(c["language"]))} · '
                f'{c["cat_zh"]}</div><p class="desc">{desc}</p></div>')
        else:
            rows.append(
                f'<div class="row"><span class="n">{i}</span>'
                f'<a href="{html.escape(c["html_url"])}">{html.escape(c["full_name"])}</a>'
                f'<span class="m"><span class="growth">{g}</span> · '
                f'★ {c["stars"]:,} · {c["cat_zh"]}</span></div>')
    items = [{"@type": "ListItem", "position": i, "name": c["full_name"],
              "url": c["html_url"]} for i, c in enumerate(ranked, 1)]
    jsonld = json.dumps({"@context": "https://schema.org",
                         "@type": "ItemList",
                         "name": f"币圈 & Web3 每日飙升榜 {d}",
                         "itemListElement": items}, ensure_ascii=False)
    title = f"币圈 & Web3 每日飙升榜 Top 50 · {d}"
    desc_meta = (f"{d} GitHub 币圈与 Web3 开源项目 Star 涨幅 Top 50，"
                 "每天 08:00 自动更新，含 DeFi、钱包、交易工具与公链生态。")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{desc_meta}">
<meta name="keywords" content="Web3,加密货币,GitHub,排行榜,DeFi,区块链,开源项目,Star涨幅">
<link rel="canonical" href="{SITE_URL}">
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<meta property="og:type" content="website">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc_meta}">
<meta property="og:url" content="{SITE_URL}">
<meta property="og:image" content="{SITE_URL}og-image.png">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{desc_meta}">
<meta name="twitter:image" content="{SITE_URL}og-image.png">
<script type="application/ld+json">{jsonld}</script>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<h1>币圈 &amp; Web3 <span class="gold">每日飙升榜</span></h1>
<p class="sub">GitHub 上涨得最快的加密货币与 Web3 开源项目 · Top 50</p>
<p class="date">{d}（北京时间）· {note}</p>
<div class="grid">
{''.join(cards)}
</div>
{''.join(rows)}
<footer>
<p>新手先看<a href="{GUIDE_URL}">加密货币入门指南</a>，从注册、KYC 到第一笔交易一页走完。</p>
<p><a href="archive.html">历史归档</a> · <a href="{REPO_URL}">GitHub 仓库</a> · 本榜只反映 Star 变化，不构成投资建议。</p>
</footer>
</div>
</body>
</html>
"""


def archive_dates(root):
    base = root / "archive"
    dates = []
    if base.exists():
        for p in base.rglob("*.md"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem):
                dates.append(p.stem)
    return sorted(dates, reverse=True)


def render_archive_index(root):
    rows = []
    for d in archive_dates(root):
        y, m, _ = d.split("-")
        url = f"{REPO_URL}/blob/main/archive/{y}/{m}/{d}.md"
        rows.append(f'<div class="row"><span class="n">·</span>'
                    f'<a href="{url}">{d} 榜单</a></div>')
    body = "\n".join(rows) or "<p>暂无归档。</p>"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>历史归档 · 币圈 &amp; Web3 每日飙升榜</title>
<meta name="description" content="币圈与 Web3 每日飙升榜历史归档索引。">
<link rel="canonical" href="{SITE_URL}archive.html">
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<h1>历史<span class="gold">归档</span></h1>
<p class="sub"><a href="./" style="color:#d4af37">← 返回今日榜单</a></p>
{body}
<footer><p>新手先看<a href="{GUIDE_URL}">加密货币入门指南</a>。</p></footer>
</div>
</body>
</html>
"""


def render_sitemap(today):
    d = today.isoformat()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{SITE_URL}</loc><lastmod>{d}</lastmod><changefreq>daily</changefreq></url>
  <url><loc>{SITE_URL}archive.html</loc><lastmod>{d}</lastmod><changefreq>daily</changefreq></url>
</urlset>
"""


def render_feed(root, today):
    items = []
    for d in archive_dates(root)[:30]:
        y, m, _ = d.split("-")
        link = f"{REPO_URL}/blob/main/archive/{y}/{m}/{d}.md"
        pub = format_datetime(datetime.fromisoformat(d).replace(
            hour=8, tzinfo=CST))
        items.append(f"""    <item>
      <title>币圈 &amp; Web3 每日飙升榜 · {d}</title>
      <link>{link}</link>
      <guid>{link}</guid>
      <pubDate>{pub}</pubDate>
      <description>{d} GitHub 币圈与 Web3 项目 Star 涨幅 Top 50。</description>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>币圈 &amp; Web3 每日飙升榜</title>
    <link>{SITE_URL}</link>
    <description>每天 08:00 更新的 GitHub 币圈与 Web3 开源项目 Top 50。</description>
    <language>zh-CN</language>
{chr(10).join(items)}
  </channel>
</rss>
"""


FAVICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<rect width="64" height="64" rx="12" fill="#0d1117"/>
<rect x="12" y="36" width="9" height="16" fill="#8b949e"/>
<rect x="27" y="26" width="9" height="26" fill="#c9d1d9"/>
<rect x="42" y="14" width="9" height="38" fill="#d4af37"/>
</svg>
"""

NOT_FOUND = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>404 · 币圈 &amp; Web3 每日飙升榜</title>
<link rel="icon" href="favicon.svg" type="image/svg+xml">
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<h1>404 <span class="gold">页面不存在</span></h1>
<p class="sub">这个页面不在榜单里。</p>
<p><a href="./" style="color:#d4af37">← 返回今日榜单</a></p>
<footer><p>新手先看<a href="{GUIDE_URL}">加密货币入门指南</a>。</p></footer>
</div>
</body>
</html>
"""

ROBOTS = f"""User-agent: *
Allow: /

Sitemap: {SITE_URL}sitemap.xml
"""


def make_og_image(path, ranked, today, seed_mode):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        print("warn: Pillow unavailable, skipping og-image", file=sys.stderr)
        return
    try:
        W, H = 1280, 640
        img = Image.new("RGB", (W, H), (13, 17, 23))
        d = ImageDraw.Draw(img)
        for i in range(H):
            d.line([(0, i), (W, i)], fill=(13 + i // 24, 17 + i // 30,
                                           23 + i // 16))
        bold = reg = None
        for cand in ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
                     "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if Path(cand).exists():
                bold = cand
                break
        for cand in ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                     "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
            if Path(cand).exists():
                reg = cand
                break

        def font(p, size):
            return ImageFont.truetype(p, size) if p else ImageFont.load_default()

        def center(y, text, f, fill):
            bb = d.textbbox((0, 0), text, font=f)
            d.text(((W - (bb[2] - bb[0])) / 2, y), text, font=f, fill=fill)

        d.rounded_rectangle([64, 64, W - 64, H - 64], radius=28,
                            outline=(212, 175, 55), width=3)
        center(130, "币圈 & Web3 每日飙升榜", font(bold, 76), (240, 240, 240))
        center(250, f"{today.isoformat()} · Top 50", font(reg, 44),
               (212, 175, 55))
        if ranked:
            top = ranked[0]
            g = growth_str(top, seed_mode)
            label = (f"榜首 {top['full_name']}  ★ {top['stars']:,}"
                     + ("" if seed_mode else f"  今日 {g}"))
            center(360, label, font(reg, 38), (201, 209, 217))
        center(460, "每天 08:00 自动更新", font(reg, 34), (139, 148, 158))
        img.save(path)
    except Exception as e:
        print(f"warn: og-image failed: {e}", file=sys.stderr)


# ----------------------------------------------------------------- main ----

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def generate(root, candidates, today):
    """Full generation given candidates; returns summary dict."""
    snapshots = load_json(root / "data/snapshots.json", {})
    cache = load_json(root / "data/translations.json", {})
    ranked, seed_mode, growth_days = build_ranking(candidates, snapshots,
                                                   today)
    desc_zh, untranslated = {}, False
    for c in ranked:
        zh, ok = translate_zh(c["description"], cache)
        desc_zh[c["full_name"]] = zh
        untranslated = untranslated or not ok
    desc_en = {c["full_name"]: c["description"] for c in ranked}

    snapshots = update_snapshots(snapshots, candidates, today)
    write(root / "data/snapshots.json",
          json.dumps(snapshots, ensure_ascii=False, indent=1, sort_keys=True))
    write(root / "data/translations.json",
          json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True))
    write(root / "README.md", render_readme(
        ranked, today, seed_mode, growth_days, "zh", desc_zh, untranslated))
    write(root / "README.en.md", render_readme(
        ranked, today, seed_mode, growth_days, "en", desc_en, False))
    write(root / f"archive/{today:%Y}/{today:%m}/{today.isoformat()}.md",
          render_archive_md(ranked, today, seed_mode, growth_days, desc_zh))
    write(root / "docs/index.html",
          render_index(ranked, today, seed_mode, growth_days, desc_zh))
    write(root / "docs/archive.html", render_archive_index(root))
    write(root / "docs/sitemap.xml", render_sitemap(today))
    write(root / "docs/robots.txt", ROBOTS)
    write(root / "docs/feed.xml", render_feed(root, today))
    write(root / "docs/favicon.svg", FAVICON)
    write(root / "docs/404.html", NOT_FOUND)
    make_og_image(root / "docs/og-image.png", ranked, today, seed_mode)
    return {"pool": len(candidates), "ranked": len(ranked),
            "seed_mode": seed_mode, "growth_days": growth_days,
            "top1": ranked[0]["full_name"] if ranked else None}


def main():
    today_env = os.environ.get("RANK_TODAY")
    today = (date.fromisoformat(today_env) if today_env
             else datetime.now(CST).date())
    fixture = os.environ.get("RANK_FIXTURE_JSON")
    if fixture:
        raw = load_json(fixture, [])
        candidates = [normalize(it) for it in raw
                      if not it.get("fork") and not it.get("archived")]
        # dedupe, keep first
        seen, dedup = set(), []
        for c in candidates:
            if c["full_name"] not in seen:
                seen.add(c["full_name"])
                dedup.append(c)
        candidates = dedup
    else:
        candidates = fetch_candidates(today)  # raises -> non-zero, no writes
    summary = generate(ROOT, candidates, today)
    print(f"done {today}: pool={summary['pool']} top={summary['ranked']} "
          f"seed={summary['seed_mode']} top1={summary['top1']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
