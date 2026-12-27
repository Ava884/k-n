#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
诊断脚本：从 GitHub Actions 的 runner 上探一探各平台接口通不通、返回长什么样。
只读、不改任何文件；KakaoPage 国内直连不通，所以要放到 Actions 上看。

  python3 screen/probe_platforms.py --keyword "태풍의 눈을 각성했다"
"""
import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def get(url, headers=None, timeout=20):
    h = {"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9", **(headers or {})}
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as e:  # 探测脚本：任何失败都原样打印
        return None, f"ERROR {type(e).__name__}: {e}"


def show(title, status, body, n=500):
    print(f"\n=== {title} → HTTP {status} ({len(body)} chars)")
    print(body[:n].replace("\n", "\\n"))


def probe_kakao(keyword, discover):
    """KakaoPage：已知能用的 overview + 几个可能的搜索地址；都不中就从网页脚本里把真实接口路径扒出来。"""
    q = urllib.parse.quote(keyword)
    hdr = {"Origin": "https://page.kakao.com", "Referer": "https://page.kakao.com/"}
    st, body = get("https://bff-page.kakao.com/api/gateway/api/v1/content/overview?series_id=65171279", hdr)
    show("Kakao overview（仓库 update_status.mjs 已在用的）", st, body, 300)
    guesses = [
        f"https://bff-page.kakao.com/api/gateway/api/v1/search/title?keyword={q}&page=0&size=5&category=webnovel",
        f"https://bff-page.kakao.com/api/gateway/api/v3/search/title?keyword={q}&page=0&size=5&category=webnovel",
        f"https://bff-page.kakao.com/api/gateway/api/v6/search/title?keyword={q}&page=0&size=5&category=webnovel",
        f"https://bff-page.kakao.com/api/gateway/api/v1/search?keyword={q}&page=0&size=5",
        f"https://bff-page.kakao.com/api/gateway/api/v2/search?keyword={q}&page=0&size=5",
        f"https://bff-page.kakao.com/api/gateway/api/v1/search/top?keyword={q}",
    ]
    for url in guesses:
        st, body = get(url, hdr)
        show("Kakao " + re.sub(r"keyword=[^&]+", "keyword=…", url.split("kakao.com")[1]), st, body, 400)
        time.sleep(0.5)
    if not discover:
        return
    st, html = get(f"https://page.kakao.com/search?keyword={q}", hdr)
    print(f"\n=== Kakao 搜索页 HTML → HTTP {st} ({len(html)} chars)")
    scripts = re.findall(r'<script[^>]+src="(https?://[^"]+\.js)"', html)
    print(f"    页面脚本 {len(scripts)} 个")
    paths = set()
    for s in scripts[:25]:
        st2, js = get(s, hdr, timeout=30)
        if st2 != 200:
            continue
        for m in re.findall(r'api/gateway/api/v\d+(?:/[A-Za-z0-9_\-]+)+', js):
            paths.add(m)
        time.sleep(0.2)
    interesting = sorted(p for p in paths if re.search(r"search|review|comment|rating|rank|genre|new|series", p, re.I))
    print(f"    从脚本里扒到 {len(paths)} 个接口路径，其中和搜索/评论/榜单有关的 {len(interesting)} 个：")
    for p in interesting[:120]:
        print("      " + p)


def probe_naver(keyword):
    """Naver Series：搜索页是服务端渲染的 HTML，看看能不能直接解析出 productNo。"""
    q = urllib.parse.quote(keyword)
    st, html = get(f"https://series.naver.com/search/search.series?t=novel&q={q}")
    print(f"\n=== Naver 搜索页 → HTTP {st} ({len(html)} chars)")
    if st != 200:
        print(html[:300])
        return
    ids = re.findall(r'productNo=(\d+)', html)
    print(f"    productNo 出现 {len(ids)} 次，去重 {len(set(ids))} 个")
    i = html.find("productNo=")
    if i >= 0:
        print("    第一个结果附近：" + re.sub(r"\s+", " ", html[max(0, i - 500): i + 900])[:1200])


def probe_google(keyword):
    """免费翻译接口（非官方，可能失效）：韩文书名 → 中文。"""
    q = urllib.parse.quote(keyword)
    url = (f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=ko&tl=zh-CN&dt=t&q={q}")
    st, body = get(url)
    show("Google translate gtx", st, body, 300)
    if st == 200:
        try:
            print("    译文：" + "".join(seg[0] for seg in json.loads(body)[0] if seg and seg[0]))
        except Exception as e:
            print("    解析失败：" + str(e))


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyword", default="태풍의 눈을 각성했다")
    ap.add_argument("--no-discover", action="store_true", help="不去扒 KakaoPage 网页脚本")
    a = ap.parse_args()
    probe_kakao(a.keyword, not a.no_discover)
    probe_naver(a.keyword)
    probe_google(a.keyword)
    print("\n[probe] done")


if __name__ == "__main__":
    main()
