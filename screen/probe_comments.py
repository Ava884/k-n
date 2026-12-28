#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
只读探测脚本：找 KakaoPage / Naver Series 的「评论区 / 评分」数据从哪来。
KakaoPage 国内直连不通，所以要在 GitHub Actions 上跑；不改仓库任何文件。

    python3 screen/probe_comments.py                 # 自动从 books.json 找一本有 KakaoPage / Naver 链接的书来试
    python3 screen/probe_comments.py --kakao 65171279 --naver 14392458

输出：接口/GraphQL 线索、尝试的候选地址的 HTTP 状态和响应片段、Naver 详情页有没有文字评论区。
"""
import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
KAKAO_HDRS = {"Origin": "https://page.kakao.com", "Referer": "https://page.kakao.com/"}
NAVER_HDRS = {"Accept-Language": "ko-KR,ko;q=0.9"}
BFF = "https://bff-page.kakao.com"


def get(url, headers=None, timeout=25, tries=2):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(1)
    return None, f"ERROR {type(last).__name__}: {last}"


def show(tag, status, body, n=400):
    print(f"\n=== {tag} → HTTP {status} ({len(body) if body else 0} chars)")
    if body:
        print(body[:n].replace("\n", "\\n"))


def find_ids_from_books(books_path):
    k = n = ""
    try:
        data = json.loads(Path(books_path).read_text(encoding="utf-8"))
        for b in (data if isinstance(data, list) else data.get("books", [])):
            s = " ".join([b.get("url") or ""] + list(b.get("urls") or []))
            if not k:
                m = re.search(r"page\.kakao\.com/content/(\d+)", s)
                if m:
                    k = m.group(1)
            if not n:
                m = re.search(r"series\.naver\.com/[^\s]*productNo=(\d+)", s)
                if m:
                    n = m.group(1)
            if k and n:
                break
    except Exception as e:
        print(f"[warn] 读 {books_path} 失败: {e}")
    return k, n


def probe_kakao(series_id):
    print("\n" + "=" * 70)
    print(f"KAKAOPAGE  series_id = {series_id}")
    print("=" * 70)
    # 1) 已知能用的 overview（仓库 update_status.mjs 在用）
    st, body = get(f"{BFF}/api/gateway/api/v1/content/overview?series_id={series_id}", KAKAO_HDRS)
    show("overview", st, body, 500)
    if st == 200:
        try:
            j = json.loads(body)
            jd = j.get("result") or j
            flat = json.dumps(jd, ensure_ascii=False)
            for kw in ("comment", "review", "rating", "star", "한줄평", "댓글", "별점"):
                if kw.lower() in flat.lower():
                    idx = flat.lower().find(kw.lower())
                    print(f"    overview 里出现 {kw!r}: …{flat[max(0, idx-80):idx+120]}…")
        except Exception:
            pass

    # 2) 抓 content 页的 JS bundle，扒和评论/评分有关的接口路径与 GraphQL 名字
    st, html = get(f"https://page.kakao.com/content/{series_id}", KAKAO_HDRS, timeout=30)
    print(f"\n=== content 页 HTML → HTTP {st} ({len(html) if html else 0} chars)")
    if not html or st != 200:
        print("    打不开 content 页（KakaoPage 可能在 Actions 上也不让抓，或需要 JS 渲染）；跳过 JS 扒接口")
        scripts = []
    else:
        scripts = re.findall(r'<script[^>]+src="(https?://[^"]+\.js)"', html)
        # 也扒内联 JSON 里的接口
        inline_paths = set(re.findall(r"api/gateway/api/v\d+(?:/[A-Za-z0-9_\-]+)+", html))
        if inline_paths:
            print("    HTML 内联里的接口路径:", " | ".join(sorted(inline_paths)))
    print(f"    页面 JS bundle 个数: {len(scripts)}")

    paths = set()
    gql_ctx = []
    kw_ctx = []
    for s in scripts[:30]:
        st2, js = get(s, KAKAO_HDRS, timeout=40, tries=1)
        if st2 != 200 or not js:
            continue
        for m in re.findall(r"api/gateway/api/v\d+(?:/[A-Za-z0-9_\-]+)+", js):
            if re.search(r"comment|review|rating|star|evaluat|reaction|like", m, re.I):
                paths.add(m)
        low = js.lower()
        for key in ("한줄평", "댓글", "comment", "review", "rating"):
            start = 0
            for _ in range(3):
                i = low.find(key.lower(), start)
                if i < 0:
                    break
                kw_ctx.append(f"[{key}] …{js[max(0, i-110):i+150].replace(chr(10), ' ')}…")
                start = i + len(key)
        for m in re.finditer(r"(?:query|mutation)\s+[A-Za-z0-9_]*(?:Comment|Review|Rating|Star|Evaluation)[A-Za-z0-9_]*", js):
            gql_ctx.append(m.group(0))
        time.sleep(0.15)
    print(f"\n    扒到 {len(paths)} 个和评论/评分有关的 REST 路径：")
    for p in sorted(paths)[:40]:
        print("      ", p)
    print(f"\n    扒到 {len(set(gql_ctx))} 个 GraphQL 操作名：")
    for g in sorted(set(gql_ctx))[:30]:
        print("      ", g)
    print(f"\n    关键词上下文（最多 25 段）：")
    seen = set()
    for c in kw_ctx:
        k = c[:80]
        if k in seen:
            continue
        seen.add(k)
        print("      ---", c[:300])
        if len(seen) >= 25:
            break

    # 3) 猜几个常见评论地址试一下（只看状态 + 片段；404/400 很正常）
    guesses = [
        f"{BFF}/api/gateway/api/v1/content/{series_id}/comments?page=0&size=20&sort=RECENT",
        f"{BFF}/api/gateway/api/v1/content/{series_id}/comments?page=0&size=20&sort=LIKE",
        f"{BFF}/api/gateway/api/v2/content/{series_id}/comments?page=0&size=20&sort=RECENT",
        f"{BFF}/api/gateway/api/v1/content/{series_id}/comment?page=0&size=20&sort=RECENT",
        f"{BFF}/api/gateway/api/v1/content/{series_id}/review?page=0&size=20&sort=RECENT",
        f"{BFF}/api/gateway/api/v1/content/{series_id}/reviews?page=0&size=20",
        f"{BFF}/api/gateway/api/v1/comment?series_id={series_id}&page=0&size=20",
        f"{BFF}/api/gateway/api/v1/content/{series_id}/rating",
    ]
    print("\n    猜地址试探（非 404 的才打印响应）：")
    for u in guesses:
        st3, b3 = get(u, KAKAO_HDRS, timeout=15, tries=1)
        short = u.split("kakao.com")[1]
        if st3 not in (404, 405):
            show(f"GUESS {short}", st3, b3, 600)
        else:
            print(f"      {short} → HTTP {st3}")
        time.sleep(0.2)


def probe_naver(product_no):
    print("\n" + "=" * 70)
    print(f"NAVER SERIES  productNo = {product_no}")
    print("=" * 70)
    st, h = get(f"https://series.naver.com/novel/detail.series?productNo={product_no}", NAVER_HDRS, timeout=30)
    print(f"=== 详情页 → HTTP {st} ({len(h) if h else 0} chars)")
    if st != 200 or not h:
        return
    # 评分块
    m = re.search(r'class="score"[\s\S]{0,200}?<em[^>]*>([\d.]+)</em>', h)
    print("    页面里的评分数字:", m.group(1) if m else "没解析到（看下面关键词）")
    for w in ("평점", "한줄평", "리뷰", "comment", "review", "평가", "참여"):
        ms = [x.start() for x in re.finditer(w, h, re.I)]
        print(f"    关键词 {w!r}: {len(ms)} 处", ("→ " + re.sub(r"\s+", " ", h[max(0, ms[0]-70):ms[0]+90])[:170]) if ms else "")
    # 有没有“评价数”之类的数字 / ajax 地址
    ajax = set(re.findall(r"[\"'](/[^\"']*(?:review|comment|rating|star)[^\"']*)[\"']", h, re.I))
    if ajax:
        print("    页面脚本里提到的相关地址:")
        for a in sorted(ajax)[:20]:
            print("      ", a[:160])


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--kakao", default="", help="KakaoPage series_id（留空自动从 books.json 找）")
    ap.add_argument("--naver", default="", help="Naver productNo（留空自动从 books.json 找）")
    ap.add_argument("--books", default="books.json")
    ap.add_argument("--only", choices=["kakao", "naver"], default=None)
    a = ap.parse_args()
    k, n = a.kakao, a.naver
    if not k or not n:
        ak, an = find_ids_from_books(a.books)
        k = k or ak
        n = n or an
    print(f"[probe] Kakao={k or '(没找到)'}  Naver={n or '(没找到)'}")
    if a.only != "naver":
        if k:
            probe_kakao(k)
        else:
            print("没有 KakaoPage 的 series_id：用 --kakao 传一个")
    if a.only != "kakao":
        if n:
            probe_naver(n)
        else:
            print("没有 Naver 的 productNo：用 --naver 传一个")
    print("\n[probe] done")


if __name__ == "__main__":
    main()
