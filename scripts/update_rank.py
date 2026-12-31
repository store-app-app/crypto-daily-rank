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


def render_table(ranked, seed_mode, lang, desc_map, growth_label=None):
    if lang == "zh":
        head = f"| 名次 | 项目 | {growth_label or '今日涨幅'} | 总 Star | 语言 | 分类 | 描述 |"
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


def svg_escape(t):
    return html.escape(str(t or ""), quote=True)


def render_banner(ranked, today):
    """Full-width banner: dark gradient, gold accents, date + today's #1."""
    d = today.isoformat()
    top1 = ranked[0]["full_name"] if ranked else "—"
    dots = "".join(
        f'<circle cx="{880 + (i % 5) * 64}" cy="{52 + (i // 5) * 52}" r="3" '
        f'fill="#e8b33d" opacity="{0.18 + (i % 4) * 0.14:.2f}"/>'
        for i in range(15))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="260" viewBox="0 0 1200 260">
<defs>
<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#0a0f1a"/><stop offset="0.62" stop-color="#10131c"/>
<stop offset="1" stop-color="#1d1608"/></linearGradient>
<linearGradient id="gold" x1="0" y1="0" x2="1" y2="0">
<stop offset="0" stop-color="#b8860b"/><stop offset="0.5" stop-color="#f2c94c"/>
<stop offset="1" stop-color="#b8860b"/></linearGradient>
</defs>
<rect width="1200" height="260" fill="url(#bg)"/>
<rect width="1200" height="4" fill="url(#gold)"/>
{dots}
<text x="64" y="66" font-family="sans-serif" font-size="23" letter-spacing="7" fill="#e8b33d">CRYPTO &amp; WEB3 DAILY RANK</text>
<text x="64" y="140" font-family="sans-serif" font-size="58" font-weight="bold" fill="#ffffff">币圈 &amp; Web3 每日飙升榜</text>
<text x="64" y="188" font-family="sans-serif" font-size="24" fill="#c9d1d9">Crypto &amp; Web3 Daily Rank · Top 50 · 每天 08:00 更新</text>
<text x="64" y="228" font-family="sans-serif" font-size="22" fill="#94a3b8">{d} · 今日第 1 名：{svg_escape(top1)}</text>
</svg>
"""


def render_share_card(ranked, today, seed_mode):
    """Today's Top 5 share card; seed edition shows total stars, labelled."""
    d = today.isoformat()
    medal = ["#f2c94c", "#c0c8d4", "#d08a4e", "#e8b33d", "#e8b33d"]
    rows = ""
    for i, c in enumerate(ranked[:5]):
        y = 216 + i * 76
        if seed_mode or c.get("growth") is None:
            val = f"★ {c['stars']:,}"
            fill = "#e8b33d"
        else:
            val = growth_str(c, seed_mode)
            fill = "#3fb950"
        rows += (
            f'<circle cx="82" cy="{y - 11}" r="24" fill="none" '
            f'stroke="{medal[i]}" stroke-width="2"/>'
            f'<text x="82" y="{y}" text-anchor="middle" font-family="sans-serif" '
            f'font-size="30" font-weight="bold" fill="{medal[i]}">{i + 1}</text>'
            f'<text x="132" y="{y}" font-family="sans-serif" font-size="33" '
            f'fill="#ffffff">{svg_escape(c["full_name"][:36])}</text>'
            f'<text x="1136" y="{y}" text-anchor="end" font-family="sans-serif" '
            f'font-size="31" font-weight="bold" fill="{fill}">{val}</text>')
    note = "首期按总 Star 排序" if seed_mode else "按 24 小时 Star 涨幅排序"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">
<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#0a0f1a"/><stop offset="1" stop-color="#1d1608"/>
</linearGradient></defs>
<rect width="1200" height="630" fill="url(#bg)"/>
<rect width="1200" height="4" fill="#e8b33d"/>
<text x="64" y="88" font-family="sans-serif" font-size="50" font-weight="bold" fill="#ffffff">币圈 &amp; Web3 每日飙升榜</text>
<text x="64" y="138" font-family="sans-serif" font-size="27" fill="#94a3b8">{d} · 今日 Top 5 · {note}</text>
{rows}
<text x="64" y="596" font-family="sans-serif" font-size="23" fill="#94a3b8">完整 Top 50 见 store-app-app.github.io/crypto-daily-rank · 每天 08:00 更新</text>
</svg>
"""


CATEGORIES = [("DeFi", "DeFi", "💱"), ("钱包", "Wallet", "👛"),
              ("交易工具", "Trading Tools", "📊"),
              ("公链生态", "Chain Ecosystems", "⛓️")]


def render_category_glance(ranked, seed_mode, lang):
    """Top 3 per category, taken from today's Top 50 in rank order."""
    blocks = []
    for zh, en, icon in CATEGORIES:
        top = [c for c in ranked if c["cat_zh"] == zh][:3]
        title = zh if lang == "zh" else en
        if not top:
            empty = "今日暂无上榜项目" if lang == "zh" else "No entries today"
            blocks.append(f"### {icon} {title}\n\n- {empty}")
            continue
        lines = [f"### {icon} {title}", ""]
        for c in top:
            g = growth_str(c, seed_mode)
            lines.append(f"- [{c['full_name']}]({c['html_url']}) · "
                         f"{g} · ★ {c['stars']:,}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_archive_links(archive_list, weekly_list, lang):
    """Fixed-height two-column table: latest 7 daily | latest 4 weekly.

    Missing editions are padded with — so the README block never grows.
    """
    daily = sorted(set(archive_list), reverse=True)[:7]
    weekly = sorted(set(weekly_list), reverse=True)[:4]
    head = ("| 最近 7 期日榜 | 最近 4 期周榜 |" if lang == "zh"
            else "| Latest 7 Daily | Latest 4 Weekly |")
    lines = [head, "|---|---|"]
    for i in range(7):
        if i < len(daily):
            ds = daily[i]
            y, m, _ = ds.split("-")
            kind = "日榜" if lang == "zh" else "Daily"
            left = f"[{ds} · {kind}](archive/{y}/{m}/{ds}.md)"
        else:
            left = "—"
        if i < len(weekly):
            ds = weekly[i]
            kind = "周榜" if lang == "zh" else "Weekly"
            right = f"[{ds} · {kind}](archive/weekly/{ds}.md)"
        else:
            right = "—"
        lines.append(f"| {left} | {right} |")
    return "\n".join(lines)


def render_readme(ranked, today, seed_mode, growth_days, lang, desc_map,
                  untranslated, archive_list=(), weekly_list=()):
    d = today.isoformat()
    table = render_table(ranked, seed_mode, lang, desc_map)
    glance = render_category_glance(ranked, seed_mode, lang)
    archive_links = render_archive_links(archive_list, weekly_list, lang)
    if lang == "zh":
        note = ("首期按总 Star 排序，明日起为 24 小时涨幅。"
                if seed_mode else
                f"按最近 {growth_days * 24} 小时 Star 涨幅排序；"
                "昨日不在候选池的项目涨幅显示 —，排在有涨幅项目之后。")
        untr = ("\n> 部分项目描述暂未翻译，保留英文原文。\n"
                if untranslated else "")
        return f"""<div align="center">

<img src="assets/banner.svg" alt="币圈 & Web3 每日飙升榜横幅" width="100%">

# 币圈 & Web3 每日飙升榜 · Crypto & Web3 Daily Rank

**GitHub 上涨得最快的加密货币与 Web3 开源项目，每天北京时间 08:00 更新 Top 50**

[![Daily Update](https://github.com/store-app-app/crypto-daily-rank/actions/workflows/daily.yml/badge.svg)](https://github.com/store-app-app/crypto-daily-rank/actions/workflows/daily.yml)
[![Site](https://img.shields.io/badge/Site-GitHub%20Pages-14100a?style=flat-square)]({SITE_URL})
[![Stars](https://img.shields.io/github/stars/store-app-app/crypto-daily-rank?style=flat-square&color=e8b33d)](https://github.com/store-app-app/crypto-daily-rank/stargazers)
[![License](https://img.shields.io/github/license/store-app-app/crypto-daily-rank?style=flat-square)](LICENSE)

<sub><b>简体中文</b> · [English](README.en.md)</sub>

[🌐 在线榜单]({SITE_URL}) · [🗂 历史归档]({SITE_URL}archive.html) · [📡 RSS 订阅]({SITE_URL}feed.xml) · [📘 新手指南]({GUIDE_URL})

</div>

---

追踪 DeFi、钱包、交易工具与公链生态的开源项目热度：候选池数百个项目每日保存 Star 快照，按 24 小时涨幅排出 Top 50，口径公开、归档可查。

<div align="center">

<img src="assets/share-card.svg" alt="今日币圈 & Web3 飙升榜 Top 5 分享卡" width="720">

<sub>今日 Top 5 · 完整 Top 50 见[在线站点]({SITE_URL})</sub>

</div>

**📍 快速入口：** [📈 今日 Top 50](#-今日-top-50) · [🧭 分类速览](#-分类速览) · [📚 历史归档](#-历史归档) · [🏅 上榜徽章](#-上榜徽章) · [📮 投稿推荐](#-投稿推荐) · [📘 新手指南](#-新手指南) · [🔍 数据口径与方法](#-数据口径与方法)

---

## 📈 今日 Top 50

> 更新日期：{d}（北京时间）｜ {note}

{table}
{untr}
---

## 🧭 分类速览

各分类取今日 Top 50 中排名最高的 3 个项目：

{glance}

---

## 📚 历史归档

{archive_links}

- [全部归档（站点）]({SITE_URL}archive.html)

---

## 🏅 上榜徽章

项目上榜后，欢迎把徽章贴到你的 README，链接回本榜单：

[![Crypto & Web3 Daily Rank 上榜项目](https://img.shields.io/badge/Crypto%20%26%20Web3%20Daily%20Rank-Top%2050-e8b33d?style=flat-square)]({REPO_URL})

```markdown
[![Crypto & Web3 Daily Rank 上榜项目](https://img.shields.io/badge/Crypto%20%26%20Web3%20Daily%20Rank-Top%2050-e8b33d?style=flat-square)]({REPO_URL})
```

---

## 📮 投稿推荐

发现值得跟踪的币圈 / Web3 开源项目？[提交 Issue 推荐]({REPO_URL}/issues/new)，注明仓库链接即可。收录标准：与币圈 / Web3 相关、Star > 100、近 90 天有更新；符合标准的项目会进入候选池，每日跟踪涨幅。

---

## 📘 新手指南

新手先看[加密货币入门指南]({GUIDE_URL})，从注册、KYC 到第一笔交易一页走完。

---

## 🔍 数据口径与方法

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

---

## 📄 License

[MIT](LICENSE)

---

<div align="center">

每天北京时间 08:00 更新 · 觉得有用请点个 ⭐ Star 支持<br>
新手先看[加密货币入门指南]({GUIDE_URL})，从注册、KYC 到第一笔交易一页走完。
行情与链上工具看 [usdtbi.com 工具大全](https://www.usdtbi.com/?utm_source=github&utm_medium=readme&utm_campaign=crypto-daily-rank)

**[🌐 在线榜单]({SITE_URL}) · [📚 历史归档]({SITE_URL}archive.html) · [📡 RSS 订阅]({SITE_URL}feed.xml) · [🌐 English](README.en.md)**

</div>
"""
    note = ("First edition ranked by total stars; from tomorrow, ranked by "
            "24-hour star growth." if seed_mode else
            f"Ranked by star growth over the last {growth_days * 24} hours; "
            "projects new to the pool show — and rank after growers.")
    return f"""<div align="center">

<img src="assets/banner.svg" alt="Crypto & Web3 Daily Rank banner" width="100%">

# Crypto & Web3 Daily Rank · 币圈 & Web3 每日飙升榜

**The fastest-rising crypto and Web3 open-source projects on GitHub — Top 50, updated daily at 08:00 (UTC+8)**

[![Daily Update](https://github.com/store-app-app/crypto-daily-rank/actions/workflows/daily.yml/badge.svg)](https://github.com/store-app-app/crypto-daily-rank/actions/workflows/daily.yml)
[![Site](https://img.shields.io/badge/Site-GitHub%20Pages-14100a?style=flat-square)]({SITE_URL})
[![Stars](https://img.shields.io/github/stars/store-app-app/crypto-daily-rank?style=flat-square&color=e8b33d)](https://github.com/store-app-app/crypto-daily-rank/stargazers)
[![License](https://img.shields.io/github/license/store-app-app/crypto-daily-rank?style=flat-square)](LICENSE)

<sub>[简体中文](README.md) · <b>English</b></sub>

[🌐 Live Rank]({SITE_URL}) · [🗂 Archive]({SITE_URL}archive.html) · [📡 RSS Feed]({SITE_URL}feed.xml) · [📘 Beginners Guide]({GUIDE_URL})

</div>

---

Tracking open-source momentum across DeFi, wallets, trading tools, and chain ecosystems: daily star snapshots of a several-hundred-project pool, ranked into a Top 50 by 24-hour growth, with a transparent methodology and a full archive.

<div align="center">

<img src="assets/share-card.svg" alt="Today's Crypto & Web3 Top 5 share card" width="720">

<sub>Today's Top 5 · Full Top 50 on the [live site]({SITE_URL})</sub>

</div>

**📍 Quick links:** [📈 Today's Top 50](#-todays-top-50) · [🧭 Category Glance](#-category-glance) · [📚 Archive](#-archive) · [🏅 Listed Badge](#-listed-badge) · [📮 Recommend a Project](#-recommend-a-project) · [📘 Beginners Guide](#-beginners-guide) · [🔍 Methodology](#-methodology)

---

## 📈 Today's Top 50

> Date: {d} (Asia/Shanghai) | {note}

{table}

---

## 🧭 Category Glance

The three highest-ranked projects per category in today's Top 50:

{glance}

---

## 📚 Archive

{archive_links}

- [Full archive (site)]({SITE_URL}archive.html)

---

## 🏅 Listed Badge

Listed here? Add the badge to your README and link back to the rank:

[![Crypto & Web3 Daily Rank Top 50](https://img.shields.io/badge/Crypto%20%26%20Web3%20Daily%20Rank-Top%2050-e8b33d?style=flat-square)]({REPO_URL})

```markdown
[![Crypto & Web3 Daily Rank Top 50](https://img.shields.io/badge/Crypto%20%26%20Web3%20Daily%20Rank-Top%2050-e8b33d?style=flat-square)]({REPO_URL})
```

---

## 📮 Recommend a Project

Know a crypto / Web3 open-source project worth tracking? [Open an issue]({REPO_URL}/issues/new) with the repository link. Inclusion criteria: crypto / Web3 related, more than 100 stars, and pushed within the last 90 days. Qualifying projects join the candidate pool and are tracked daily.

---

## 📘 Beginners Guide

New to crypto? Start with the [Crypto Beginners Guide]({GUIDE_URL}) — sign-up, KYC, and your first trade on one page.

---

## 🔍 Methodology

<details>
<summary>Methodology details</summary>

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

---

## 📄 License

[MIT](LICENSE)

---

<div align="center">

Updated daily at 08:00 (UTC+8) · Leave a ⭐ Star if you find it useful<br>
New to crypto? Start with the [Crypto Beginners Guide]({GUIDE_URL}) — sign-up, KYC, and your first trade on one page.
Explore market data and on-chain tools at [usdtbi.com](https://www.usdtbi.com/?utm_source=github&utm_medium=readme&utm_campaign=crypto-daily-rank-en).

**[🌐 Live Rank]({SITE_URL}) · [📚 Archive]({SITE_URL}archive.html) · [📡 RSS Feed]({SITE_URL}feed.xml) · [🌐 简体中文](README.md)**

</div>
"""


def render_archive_md(ranked, today, seed_mode, growth_days, desc_map):
    d = today.isoformat()
    note = ("首期按总 Star 排序。" if seed_mode
            else f"按最近 {growth_days * 24} 小时 Star 涨幅排序。")
    return (f"# 币圈 & Web3 每日飙升榜 · {d}\n\n"
            f"> {note} [返回仓库]({REPO_URL}) · "
            f"[加密货币入门指南]({GUIDE_URL})\n\n"
            + render_table(ranked, seed_mode, "zh", desc_map) + "\n")


def build_weekly(candidates, snapshots, today):
    """Weekly Top 50 by ~7-day growth; None when no usable snapshot.

    Picks the prior snapshot closest to 7 days ago and requires it to be
    at least 5 days old, otherwise the weekly board would be meaningless.
    Returns (ranked, growth_days) with growth set on each candidate copy.
    """
    target = today - timedelta(days=7)
    prior = [d for d in snapshots if d < today.isoformat()]
    if not prior:
        return None
    base = min(prior, key=lambda d: abs((date.fromisoformat(d) - target).days))
    gap = (today - date.fromisoformat(base)).days
    if gap < 5:
        return None
    pool = [dict(c) for c in candidates]
    ranked, _, _ = build_ranking(pool, {base: snapshots[base]}, today)
    return ranked, gap


def render_weekly_md(ranked, today, growth_days, desc_map):
    d = today.isoformat()
    return (f"# 币圈 & Web3 每周飙升榜（周榜） · {d}\n\n"
            f"> 按最近 {growth_days} 天 Star 涨幅排序，每周一更新。"
            f"[返回仓库]({REPO_URL}) · "
            f"[加密货币入门指南]({GUIDE_URL})\n\n"
            + render_table(ranked, False, "zh", desc_map, "本周涨幅") + "\n")


CSS = """
*{box-sizing:border-box}body{margin:0;background:#0a0f1a;color:#e6edf3;
font-family:-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;
font-variant-numeric:tabular-nums}
header.hero{position:relative;overflow:hidden;text-align:center;
padding:58px 20px 42px;border-bottom:1px solid #2a2415;
background:radial-gradient(760px 320px at 50% -130px,rgba(232,179,61,.16),transparent 65%),
radial-gradient(520px 240px at 88% -70px,rgba(232,179,61,.07),transparent 65%),
linear-gradient(180deg,#10131c,#0a0f1a)}
header.hero::before{content:"";position:absolute;left:0;right:0;top:0;height:4px;
background:linear-gradient(90deg,#b8860b,#f2c94c,#b8860b)}
.kicker{letter-spacing:.42em;text-indent:.42em;color:#e8b33d;font-size:12px;
font-weight:700;font-family:ui-monospace,Menlo,Consolas,monospace}
h1{font-size:clamp(30px,5.4vw,46px);margin:14px 0 8px;line-height:1.15}
h1 .gold{color:#f2c94c}
.sub{color:#94a3b8;margin:4px 0;font-size:15px}
.date{display:inline-block;margin-top:16px;padding:6px 16px;border-radius:999px;
border:1px solid #4a3d16;background:rgba(232,179,61,.08);color:#f2c94c;
font-weight:600;font-size:14px}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 56px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));
gap:14px;margin:8px 0 24px}
.card{background:linear-gradient(180deg,#141926,#10131c);border:1px solid #262d3d;
border-radius:16px;padding:18px;box-shadow:0 1px 2px rgba(0,0,0,.4),
0 12px 28px -18px rgba(0,0,0,.7);transition:border-color .15s,transform .15s}
.card:hover{border-color:#4a3d16;transform:translateY(-2px)}
.card .rank{color:#e8b33d;font-weight:800;font-size:20px;margin-right:8px}
.card.top1{border-color:#8a6d1f}.card.top1 .rank{color:#f2c94c}
.card.top2 .rank{color:#c0c8d4}.card.top3 .rank{color:#d08a4e}
.card a{color:#e6edf3;text-decoration:none;font-weight:600;word-break:break-all}
.card a:hover{color:#f2c94c}.meta{color:#8b949e;font-size:13px;margin:8px 0}
.growth{color:#3fb950;font-weight:700}.desc{color:#c9d1d9;font-size:14px;
line-height:1.55;margin:0}
.row{display:flex;gap:14px;align-items:baseline;padding:9px 4px;
border-bottom:1px solid #1c2230;font-size:14px}
.row .n{color:#e8b33d;width:34px;text-align:right;font-weight:700}
.row a{color:#e6edf3;text-decoration:none;font-weight:600}
.row a:hover{color:#f2c94c}
.row .m{color:#8b949e;margin-left:auto;white-space:nowrap}
footer{margin-top:40px;color:#8b949e;font-size:14px;line-height:1.8;
border-top:1px solid #1c2230;padding-top:20px}
footer a{color:#f2c94c}
details.month{border:1px solid #262d3d;border-radius:14px;margin:12px 0;
background:#10131c;padding:6px 16px 14px}
details.month summary{cursor:pointer;font-weight:700;font-size:16px;
padding:10px 2px;color:#e6edf3}
details.month summary .cnt{color:#8b949e;font-weight:400;font-size:13px}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:8px;margin-top:8px}
.days a{display:block;text-align:center;padding:9px 2px;border:1px solid #262d3d;
border-radius:10px;color:#c9d1d9;text-decoration:none;font-size:13px;
font-family:ui-monospace,Menlo,Consolas,monospace}
.days a:hover{border-color:#4a3d16;color:#f2c94c}
.days a.weekly{border-color:#8a6d1f;color:#f2c94c;font-weight:700;
background:rgba(232,179,61,.08)}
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
            medal = f" top{i}" if i <= 3 else ""
            cards.append(
                f'<div class="card{medal}"><span class="rank">#{i}</span> '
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
<header class="hero">
<div class="kicker">CRYPTO &amp; WEB3 DAILY RANK</div>
<h1>币圈 &amp; Web3 <span class="gold">每日飙升榜</span></h1>
<p class="sub">GitHub 上涨得最快的加密货币与 Web3 开源项目 · Top 50 · 每天 08:00 更新</p>
<p class="date">{d}（北京时间）· {note}</p>
</header>
<div class="wrap">
<div class="grid">
{''.join(cards)}
</div>
{''.join(rows)}
<footer>
<p>新手先看<a href="{GUIDE_URL}">加密货币入门指南</a>，从注册、KYC 到第一笔交易一页走完。</p>
<p>行情与链上工具看 <a href="https://www.usdtbi.com/?utm_source=github&utm_medium=readme&utm_campaign=crypto-daily-rank">usdtbi.com 工具大全</a>。</p>
<p><a href="archive.html">历史归档</a> · <a href="{REPO_URL}">GitHub 仓库</a> · 本榜只反映 Star 变化，不构成投资建议。</p>
</footer>
</div>
</body>
</html>
"""


def archive_dates(root):
    """Daily archive dates (archive/YYYY/MM/*.md), newest first."""
    base = root / "archive"
    dates = []
    if base.exists():
        for p in base.rglob("*.md"):
            if "weekly" in p.parts:
                continue
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem):
                dates.append(p.stem)
    return sorted(set(dates), reverse=True)


def weekly_dates(root):
    """Weekly archive dates (archive/weekly/*.md), newest first."""
    base = root / "archive" / "weekly"
    dates = []
    if base.exists():
        for p in base.glob("*.md"):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem):
                dates.append(p.stem)
    return sorted(set(dates), reverse=True)


def group_by_month(daily, weekly):
    """[(YYYY-MM, [daily dates asc], [weekly dates asc]), ...] newest month first."""
    months = {}
    for d in daily:
        months.setdefault(d[:7], ([], []))[0].append(d)
    for d in weekly:
        months.setdefault(d[:7], ([], []))[1].append(d)
    return [(ym, sorted(v[0]), sorted(v[1]))
            for ym, v in sorted(months.items(), reverse=True)]


def render_archive_readme(root):
    """archive/README.md index, grouped by year-month."""
    lines = ["# 历史归档 · 币圈 & Web3 每日飙升榜", "",
             "每日榜单按年月归档；每周一另有周榜（按 7 天 Star 涨幅）。"
             "站点版归档页按月折叠，见仓库 README 的全部归档链接。", ""]
    groups = group_by_month(archive_dates(root), weekly_dates(root))
    if not groups:
        lines.append("暂无归档。")
    for ym, daily, weekly in groups:
        y, m = ym.split("-")
        lines += [f"## {y} 年 {int(m)} 月", ""]
        for d in reversed(daily):
            lines.append(f"- [{d} · 日榜]({y}/{m}/{d}.md)")
        for d in reversed(weekly):
            lines.append(f"- [{d} · 周榜](weekly/{d}.md)")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_archive_index(root):
    groups = group_by_month(archive_dates(root), weekly_dates(root))
    blocks = []
    for i, (ym, daily, weekly) in enumerate(groups):
        y, m = ym.split("-")
        chips = []
        for d in daily:
            url = f"{REPO_URL}/blob/main/archive/{y}/{m}/{d}.md"
            chips.append(f'<a href="{url}" title="{d} · 日榜">{d[5:]}</a>')
        for d in weekly:
            url = f"{REPO_URL}/blob/main/archive/weekly/{d}.md"
            chips.append(f'<a class="weekly" href="{url}" '
                         f'title="{d} · 周榜">周榜 {d[5:]}</a>')
        open_attr = " open" if i == 0 else ""
        blocks.append(
            f'<details class="month"{open_attr}>'
            f"<summary>{y} 年 {int(m)} 月 "
            f'<span class="cnt">（日榜 {len(daily)} 期 · 周榜 {len(weekly)} 期）</span>'
            f'</summary><div class="days">{"".join(chips)}</div></details>')
    body = "\n".join(blocks) or "<p>暂无归档。</p>"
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
    weekly = build_weekly(candidates, snapshots, today) \
        if today.weekday() == 0 else None
    if weekly:
        for c in weekly[0]:
            if c["full_name"] not in desc_zh:
                zh, _ = translate_zh(c["description"], cache)
                desc_zh[c["full_name"]] = zh
        write(root / "data/translations.json",
              json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True))
    archive_list = archive_dates(root)
    if today.isoformat() not in archive_list:
        archive_list.append(today.isoformat())
    weekly_list = weekly_dates(root)
    if weekly and today.isoformat() not in weekly_list:
        weekly_list.append(today.isoformat())
    write(root / "assets/banner.svg", render_banner(ranked, today))
    write(root / "assets/share-card.svg",
          render_share_card(ranked, today, seed_mode))
    write(root / "README.md", render_readme(
        ranked, today, seed_mode, growth_days, "zh", desc_zh, untranslated,
        archive_list, weekly_list))
    write(root / "README.en.md", render_readme(
        ranked, today, seed_mode, growth_days, "en", desc_en, False,
        archive_list, weekly_list))
    write(root / f"archive/{today:%Y}/{today:%m}/{today.isoformat()}.md",
          render_archive_md(ranked, today, seed_mode, growth_days, desc_zh))
    if weekly:
        write(root / f"archive/weekly/{today.isoformat()}.md",
              render_weekly_md(weekly[0], today, weekly[1], desc_zh))
    write(root / "archive/README.md", render_archive_readme(root))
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
