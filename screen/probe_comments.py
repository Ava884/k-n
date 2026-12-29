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


def request(url, headers=None, data=None, timeout=20, tries=1):
    """GET（data=None）或 POST JSON（data=dict）；返回 (status, body)。"""
    last = None
    for _ in range(tries):
        try:
            hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=hdrs,
                                         method="POST" if data is not None else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(1)
    return None, f"ERROR {type(last).__name__}: {last}"


def post_form(url, headers=None, data=None, timeout=20, tries=1):
    """POST application/x-www-form-urlencoded（Kakao gateway 的 axios 封装在没显式 JSON 头时就是发这种）。"""
    last = None
    for _ in range(tries):
        try:
            hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {}),
                    "Content-Type": "application/x-www-form-urlencoded"}
            body = urllib.parse.urlencode({k: v for k, v in (data or {}).items() if v is not None}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(1)
    return None, f"ERROR {type(last).__name__}: {last}"


def find_key_obj(o, required):
    """递归找第一个同时含 required 里所有 key 的 dict。"""
    if isinstance(o, dict):
        if all(k in o for k in required):
            return o
        for v in o.values():
            r = find_key_obj(v, required)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = find_key_obj(v, required)
            if r is not None:
                return r
    return None


def parse_kakao_id(v):
    """接受 series_id 数字，或完整链接（page.kakao.com/content/123456）。"""
    v = str(v or "").strip()
    m = re.search(r"content/(\d+)", v)
    if m:
        return m.group(1)
    m = re.search(r"(\d+)", v)
    return m.group(1) if m else v


def parse_naver_no(v):
    """接受 productNo 数字，或完整链接（series.naver.com/novel/detail.series?productNo=123456）。"""
    v = str(v or "").strip()
    m = re.search(r"productNo=(\d+)", v, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(\d+)", v)
    return m.group(1) if m else v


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


def probe_kakao(series_id, single_override=""):
    print("\n" + "=" * 70)
    print(f"KAKAOPAGE  series_id = {series_id}")
    print("=" * 70)
    kh = dict(KAKAO_HDRS, Referer=f"https://page.kakao.com/content/{series_id}")
    # 1) 已知能用的 overview（仓库 update_status.mjs 在用）
    ctx = {}
    if single_override:
        ctx["single_id"] = int(single_override) if str(single_override).isdigit() else single_override
        print("    用 --single 指定的 singleid:", ctx["single_id"])
    st, body = get(f"{BFF}/api/gateway/api/v1/content/overview?series_id={series_id}", kh, tries=3)
    show("overview", st, body, 500)
    if st == 200:
        try:
            j = json.loads(body)
            jd = j.get("result") or j
            c = find_key_obj(jd, ["comment_count"]) or {}
            print("    overview 概要:", {k: c.get(k) for k in
                                        ("view_count", "rating_count", "rating_sum", "comment_count", "rating", "star")})
            if c:
                try:
                    avg10 = round(float(c.get("rating_sum") or 0) / float(c.get("rating_count") or 1), 2)
                    print(f"    rating_sum/rating_count = {avg10}（看是 10 分制还是别的）")
                except Exception:
                    pass
            pv = c.get("preview") or jd.get("preview") or {}
            if isinstance(pv, dict) and pv:
                print("    preview keys:", list(pv.keys()))
                print("    preview.sort_opt（评论排序选项）:", json.dumps(pv.get("sort_opt"), ensure_ascii=False)[:1500])
                print("    preview.comment（一条预览评论）:", json.dumps(pv.get("comment"), ensure_ascii=False)[:1500])
                it = pv.get("item") or {}
                if it.get("product_id"):
                    ctx["single_id"] = it.get("product_id")
                    print("    preview.item.product_id（singleid 候选）:", it.get("product_id"))
            pc = jd.get("page_continue") or {}
            if not ctx.get("single_id") and pc.get("first_read_product_id"):
                ctx["single_id"] = pc.get("first_read_product_id")
            if pc.get("first_read_product_id"):
                ctx["first_read"] = pc.get("first_read_product_id")
                print("    first_read_product_id:", pc.get("first_read_product_id"))
        except Exception as ex:
            print("    overview JSON 解析失败:", ex)

    # 0) 快速路径（已确认可行）：form-urlencoded 的 {seriesid, page:0} 返回 200。
    #    先用它解析结构（sort_opt_list / is_end / total_count / 翻页），成功就不再下载 content 页和 25 个 JS bundle
    lc_fast = f"{BFF}/api/gateway/api/v8/store/community/list/comment"
    fst, fbody = post_form(lc_fast, kh, data={"seriesid": series_id, "page": 0}, timeout=30, tries=3)
    print(f"\n=== [fast] form {{seriesid, page:0}} → HTTP {fst} ({len(fbody) if fbody else 0} chars)")
    if fst == 200 and fbody:
        try:
            fj = json.loads(fbody)
            print("    顶层 keys:", list(fj.keys()))
            cl = fj.get("comment_list") or []
            print(f"    comment_list 条数: {len(cl)} | is_end={fj.get('is_end')} total_count={fj.get('total_count')} "
                  f"best_total_count={fj.get('best_total_count')}")
            print("    selected_sort_opt:", json.dumps(fj.get("selected_sort_opt"), ensure_ascii=False)[:300])
            print("    sort_opt_list:", json.dumps(fj.get("sort_opt_list"), ensure_ascii=False)[:600])
            if cl:
                c0 = cl[0]
                print("    第1条 keys:", list(c0.keys()))
                print("    第1条:", json.dumps({k: c0.get(k) for k in ("comment_uid", "comment", "like_count", "reply_count",
                                                                            "create_dt", "user_name", "single_id", "title",
                                                                            "is_best", "parent_uid")}, ensure_ascii=False)[:500])
                print("    like_count 前12:", [x.get("like_count") for x in cl[:12]])
                print("    create_dt 前3:", [x.get("create_dt") for x in cl[:3]])
            # 用 sort_opt_list 里的 param 各试一次（看「最新 / 最多赞」各对应哪个 sort_opt 值）
            for so in (fj.get("sort_opt_list") or [])[:4]:
                pv = so.get("param") if isinstance(so, dict) else so
                if not pv:
                    continue
                s2, b2 = post_form(lc_fast, kh, data={"seriesid": series_id, "page": 0, "sort_opt": pv}, timeout=30, tries=2)
                tag = f"    sort_opt={pv}（{so.get('name') if isinstance(so, dict) else ''}）"
                if s2 == 200 and b2:
                    try:
                        j2 = json.loads(b2)
                        c2 = j2.get("comment_list") or []
                        print(f"{tag} → HTTP 200 条数={len(c2)} 首条 like={c2[0].get('like_count') if c2 else None} "
                              f"dt={c2[0].get('create_dt') if c2 else None} is_end={j2.get('is_end')} "
                              f"sel={json.dumps(j2.get('selected_sort_opt'), ensure_ascii=False)[:120]}")
                    except Exception:
                        print(f"{tag} → HTTP 200（解析失败）{b2[:120]}")
                else:
                    print(f"{tag} → HTTP {s2} {(b2 or '')[:120]}")
                time.sleep(0.4)
            # 翻页：光 page=1 会重复第 0 页；组件 getNextPageParam 还会带 last_comment_uid / last_like_count / last_created_dt
            def _cursor_tail(clx):
                if not clx:
                    return {}
                x = clx[-1]
                dt = x.get("create_dt") or ""
                if "T" in dt:
                    dt = dt[:19].replace("T", " ")
                return {"last_comment_uid": x.get("comment_uid"), "last_like_count": x.get("like_count"),
                        "last_created_dt": dt}
            for so_ in ("like", "latest"):
                s0x, b0x = post_form(lc_fast, kh, data={"seriesid": series_id, "page": 0, "sort_opt": so_}, timeout=30, tries=2)
                if not (s0x == 200 and b0x):
                    print(f"    [cursor] sort_opt={so_} page0 → HTTP {s0x}")
                    continue
                try:
                    j0 = json.loads(b0x)
                    c0x = j0.get("comment_list") or []
                    u0 = {x.get("comment_uid") for x in c0x}
                    tail = _cursor_tail(c0x)
                    payload = {"seriesid": series_id, "page": 1, "sort_opt": so_, **tail}
                    s1x, b1x = post_form(lc_fast, kh, data=payload, timeout=30, tries=2)
                    if s1x == 200 and b1x:
                        j1 = json.loads(b1x)
                        c1x = j1.get("comment_list") or []
                        print(f"    [cursor] sort_opt={so_} page=1+last_* → HTTP 200 条数={len(c1x)} is_end={j1.get('is_end')} "
                              f"与第0页重复={sum(1 for x in c1x if x.get('comment_uid') in u0)}/{len(c1x)} "
                              f"首条 like={c1x[0].get('like_count') if c1x else None} dt={c1x[0].get('create_dt') if c1x else None}")
                    else:
                        print(f"    [cursor] sort_opt={so_} page=1+last_* → HTTP {s1x} {(b1x or '')[:160]}")
                except Exception as ex:
                    print(f"    [cursor] sort_opt={so_} 解析失败:", ex)
                time.sleep(0.4)
        except Exception as ex:
            print("    fast 解析失败:", ex, fbody[:200])
        # 带 singleid（按某一话）的默认排序
        fr = ctx.get("first_read") or ctx.get("single_id")
        if fr:
            s4, b4 = post_form(lc_fast, kh, data={"seriesid": series_id, "singleid": fr, "page": 0}, timeout=30, tries=2)
            if s4 == 200 and b4:
                try:
                    j4 = json.loads(b4)
                    c4 = j4.get("comment_list") or []
                    print(f"    singleid={fr} → HTTP 200 条数={len(c4)} is_end={j4.get('is_end')} total={j4.get('total_count')} "
                          f"首条 dt={c4[0].get('create_dt') if c4 else None} like={c4[0].get('like_count') if c4 else None} "
                          f"sel={json.dumps(j4.get('selected_sort_opt'), ensure_ascii=False)[:120]}")
                except Exception:
                    print("    singleid 探测解析失败", b4[:150])
            else:
                print(f"    singleid={fr} → HTTP {s4} {(b4 or '')[:150]}")
        print("\n[fast] Kakao 快速路径完成，跳过 content 页 / JS 分析")
        return
    else:
        print("    fast 请求未成功，继续走原来的 JS 分析路径")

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
        if not ctx.get("single_id"):
            m_pid = re.search(r'"(?:first_read_product_id|product_id|productId|singleId|single_id)"\s*:\s*(\d+)', html)
            if m_pid:
                ctx["single_id"] = int(m_pid.group(1))
                print("    从 content 页 HTML 里找到 product_id（singleid 候选）:", ctx["single_id"])
    print(f"    页面 JS bundle 个数: {len(scripts)}")

    paths = set()
    gql_ctx = []
    kw_ctx = []
    deep_ctx = []
    sort_ctx = []
    sortopt_ctx = []
    mod_dump = None
    mod_full = None
    sortopt_mod = None
    input_ctx = []
    sorttype_ctx = []
    initsort_ctx = []
    sort_literals = []
    m91830 = None
    m37498 = None
    for s in scripts[:30]:
        st2, js = get(s, KAKAO_HDRS, timeout=40, tries=1)
        if st2 != 200 or not js:
            continue
        for m in re.findall(r"api/gateway/api/v\d+(?:/[A-Za-z0-9_\-]+)+", js):
            if re.search(r"comment|review|rating|star|evaluat|reaction|like", m, re.I):
                paths.add(m)
        if len(deep_ctx) < 5:
            for m in re.finditer(r"community/list/comment", js):
                deep_ctx.append(js[max(0, m.start() - 900):m.start() + 700].replace("\n", " "))
                if len(deep_ctx) >= 5:
                    break
        if len(sort_ctx) < 12:
            for m in re.finditer(r"lastCommentUid|lastLikeCount|lastCreatedDt|parentUid", js):
                if len(sort_ctx) >= 12:
                    break
                sort_ctx.append(js[max(0, m.start() - 300):m.start() + 300].replace("\n", " "))
        if len(sort_ctx) < 12:
            for m in re.finditer(r"orderBy|orderby", js):
                if len(sort_ctx) >= 12:
                    break
                sort_ctx.append(js[max(0, m.start() - 180):m.start() + 220].replace("\n", " "))
        if len(sort_ctx) < 12:
            for m in re.finditer(r'["\'](?:RECENT|LIKE|BEST|POPULAR|NEW|FAMOUS)["\']', js):
                if len(sort_ctx) >= 12:
                    break
                sort_ctx.append(js[max(0, m.start() - 120):m.start() + 160].replace("\n", " "))
        if mod_dump is None and "69498:function" in js:
            i0 = js.find("69498:function")
            mod_dump = js[i0:i0 + 6000].replace("\n", " ")
            # 截出整个 module 69498（到下一个 `,NNNNN:function(` 为止，最多 22 万字符）
            tail = js[i0 + 20:i0 + 220000]
            mn = re.search(r",\d{2,6}:function\(", tail)
            mod_full = js[i0:i0 + 20 + (mn.start() if mn else 60000)]
        if len(sortopt_ctx) < 8:
            for m in re.finditer(r"sort_opt_list|sortOptList", js):
                sortopt_ctx.append(js[max(0, m.start() - 420):m.start() + 420])
                if len(sortopt_ctx) >= 8:
                    break
        if sortopt_mod is None and "44964:function" in js:
            i4 = js.find("44964:function")
            sortopt_mod = js[i4:i4 + 2400]
        if len(input_ctx) < 24:
            for m in re.finditer(r"commentListInput", js):
                input_ctx.append(js[max(0, m.start() - 420):m.start() + 420])
                if len(input_ctx) >= 24:
                    break
        if len(sorttype_ctx) < 16:
            for m in re.finditer(r"sortType:", js):
                sorttype_ctx.append(js[max(0, m.start() - 240):m.start() + 260])
                if len(sorttype_ctx) >= 16:
                    break
        if m91830 is None and "91830:function" in js:
            i9 = js.find("91830:function")
            m91830 = js[i9:i9 + 2400]
        if m37498 is None and "37498:function" in js:
            i7 = js.find("37498:function")
            m37498 = js[i7:i7 + 1400]
        if len(initsort_ctx) < 8:
            for m in re.finditer(r"initialSortType", js):
                initsort_ctx.append(js[max(0, m.start() - 330):m.start() + 330])
                if len(initsort_ctx) >= 8:
                    break
        if len(sort_literals) < 8:
            for m in re.finditer(r'sortType\s*[:=]\s*["\']([A-Za-z0-9_\-]+)["\']', js):
                if m.group(1) not in sort_literals:
                    sort_literals.append(m.group(1))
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
    print(f"\n    community/list/comment 调用上下文（最多 5 段，看参数名/GET还是POST）：")
    for c in deep_ctx[:5]:
        print("      ---", c[:1400])
    print(f"\n    Kakao 排序参数/调用方上下文（最多 10 段）：")
    for c in sort_ctx[:10]:
        print("      ---", c[:420])
    if mod_dump:
        print("\n    module 69498 片段（含 list/comment 调用方的组件代码，前 1500 字）：")
        print("      ", mod_dump[:1500])
    # 在 module 69498 里找 infiniteCommentList（评论列表 hook）的完整代码：它构造 T 的请求体
    if mod_full:
        ic = mod_full.find("infiniteCommentList:function")
        if ic < 0:
            ic = mod_full.find("infiniteCommentList")
        if ic >= 0:
            print("\n    [Kakao] infiniteCommentList hook 源码（构造 list/comment 请求体的地方，截 2600 字）：")
            print("      >>>", mod_full[ic:ic + 2600].replace("\n", " "))
        print("\n    [Kakao] module 69498 里所有 T(...) 调用处（排除 function T 定义本身）：")
        n_t = 0
        for m in re.finditer(r"(?:^|[^\w$.])T\(", mod_full):
            pre = mod_full[max(0, m.start() - 14):m.start() + 3]
            if "function T(" in pre:
                continue
            print("      >>>", mod_full[max(0, m.start() - 260):m.start() + 300].replace("\n", " "))
            n_t += 1
            if n_t >= 8:
                break
        print(f"      （共找到 {n_t} 处 T( 调用）")
        # infiniteCommentList 用的是 t.commentListInput；找它在哪构造（那里有 seriesId/productId/sortType/orderBy 的实际取值）
        print("\n    [Kakao] commentListInput 的构造处（module 69498 里）：")
        n_c = 0
        for m in re.finditer(r"commentListInput", mod_full):
            print("      >>>", mod_full[max(0, m.start() - 420):m.start() + 420].replace("\n", " "))
            n_c += 1
            if n_c >= 6:
                break
        if n_c == 0:
            print("      （module 69498 里没有，到整个 bundle 里找）")
    # sortOptVo -> {…} 的映射模块（44964），看排序选项对象有哪些字段（param/type/title…）
    if sortopt_mod:
        print("\n    [Kakao] sortOptVo 映射模块（module 44964）源码（截 1600 字）：")
        print("      >>>", sortopt_mod[:1600].replace("\n", " "))
    if sortopt_ctx:
        print("\n    [Kakao] 全 bundle 里 sort_opt_list / sortOptList 相关（最多 4 段）：")
        for c in sortopt_ctx[:4]:
            print("      >>>", c.replace("\n", " ")[:840])
    if input_ctx:
        print("\n    [Kakao] 全 bundle 里 commentListInput 出现处（排除 queryKey/getKey 的，最多 10 段）：")
        shown = 0
        for c in input_ctx:
            cc = c.replace("\n", " ")
            if "getKey" in cc or "queryKey" in cc:
                continue
            print("      >>>", cc[:860])
            shown += 1
            if shown >= 10:
                break
        if shown == 0:
            print("      （全都带 queryKey/getKey，直接看前 4 段）")
            for c in input_ctx[:4]:
                print("      >>>", c.replace("\n", " ")[:860])
    if sorttype_ctx:
        print("\n    [Kakao] 全 bundle 里 sortType: 出现处（看 sortType 的取值从哪来，最多 16 段）：")
        for c in sorttype_ctx[:16]:
            print("      >>>", c.replace("\n", " ")[:520])
    if m91830:
        print("\n    [Kakao] 模块 91830（请求封装 g.d，看它自动加了哪些 header / 参数，截 2400 字）：")
        print("      >>>", m91830.replace("\n", " "))
    if initsort_ctx:
        print("\n    [Kakao] initialSortType 出现处（看默认排序值是哪个字面量，最多 8 段）：")
        for c in initsort_ctx[:8]:
            print("      >>>", c.replace("\n", " ")[:660])
    if m37498:
        print("\n    [Kakao] 模块 37498（m.Y 请求体预处理函数，看是不是丢 undefined / 转 key，截 1400 字）：")
        print("      >>>", m37498.replace("\n", " "))
    print("\n    [Kakao] JS 里 sortType 字面量候选:", sort_literals)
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

    # 3) 按 JS 里的真实调用试评论列表：
    #    POST /api/gateway/api/v8/store/community/list/comment
    #    data: {seriesid, singleid, parentuid, last_comment_uid, last_like_count, last_created_dt, orderby, page, size, sort_opt}
    sid = int(series_id) if str(series_id).isdigit() else series_id
    lc = f"{BFF}/api/gateway/api/v8/store/community/list/comment"
    single = ctx.get("single_id")
    if not single and str(series_id) == "65171279":
        single = 65191034  # 第一次探测日志里 overview.preview.item.product_id（1화）
        print("    singleid 用上次日志里记的 65191034（1화）")
    print(f"\n    list/comment 用的 singleid（=第一话 product_id）候选: {single}")
    # singleid 用第一话的 product_id（overview.page_continue.first_read_product_id）最可能对；
    # 上一轮用 preview.item.product_id(最新话?) 返回 400，可能就是这个不对
    singles = []
    for v in (ctx.get("first_read"), ctx.get("single_id"), 0, None):
        if v not in singles:
            singles.append(v)
    print("    singleid 候选尝试顺序:", singles)
    # 日志里组件 eD() 的真实首次请求：{commentListInput:{page:0, seriesId, sortType: selectedSortOpt?.param}}
    # → 请求体只有 {seriesid, page}（plus 可选 singleid / sort_opt），没有 size / orderby / parentuid！
    fr, pv = ctx.get("first_read"), ctx.get("single_id")
    attempts = [
        ("A 极简 {seriesid,page:0}（组件首次发现排序选项的请求）", {"seriesid": sid, "page": 0}),
        ("B 极简 + singleid=first_read", {"seriesid": sid, "singleid": fr, "page": 0}),
        ("C 极简 + singleid=preview", {"seriesid": sid, "singleid": pv, "page": 0}),
        ("D 极简 + size=20", {"seriesid": sid, "page": 0, "size": 20}),
        ("E 极简 + orderby=RECENT", {"seriesid": sid, "page": 0, "orderby": "RECENT"}),
        ("F 极简 + sort_opt=RECENT", {"seriesid": sid, "page": 0, "sort_opt": "RECENT"}),
    ]
    for v in sort_literals[:5]:
        attempts.append((f"G 极简 + sort_opt={v}（JS 里的字面值）", {"seriesid": sid, "page": 0, "sort_opt": v}))
    print("    用真实接口 list/comment 试评论列表——form-urlencoded（axios 封装默认发这种；每项最多试 3 次、30 秒超时）：")
    for tag, payload in attempts:
        st3, b3 = post_form(lc, kh, data=payload, timeout=30, tries=3)
        print(f"      [FORM] {tag} → HTTP {st3}")
        if st3 == 200 and b3:
            show(f"LIST-COMMENT FORM {tag}", st3, b3, 2000)
        elif st3 not in (404, 405) and b3:
            print("         ", str(b3)[:300].replace("\n", "\\n"))
        time.sleep(0.6)


def probe_naver(product_no):
    print("\n" + "=" * 70)
    print(f"NAVER SERIES  productNo = {product_no}")
    print("=" * 70)
    st, h = get(f"https://series.naver.com/novel/detail.series?productNo={product_no}", NAVER_HDRS, timeout=30)
    print(f"=== 详情页 → HTTP {st} ({len(h) if h else 0} chars)")
    if st != 200 or not h:
        return
    # ---- 快速路径（已确认）：评论区 = WebtoonCommonComment → GET /comment/api/community/v2/posts?pageId=novel_<no> ----
    mw = re.search(r"groupId:\s*['\"]([^'\"]+)['\"]\s*,\s*pageId:\s*['\"]([^'\"]+)['\"]", h)
    if mw:
        gid, pid = mw.group(1), mw.group(2)
        pre = re.search(r"prefixUrl:\s*['\"]([^'\"]+)['\"]", h)
        pre = pre.group(1) if pre else "/comment/api/community/"
        tick = re.search(r"Service-Ticket-Id['\"]?\s*:\s*['\"]([^'\"]+)['\"]", h)
        tick = tick.group(1) if tick else "series_novel"
        print(f"    评论区配置: groupId={gid} pageId={pid} prefixUrl={pre} ticket={tick}")
        hdr2 = dict(NAVER_HDRS, **{"Service-Ticket-Id": tick, "Accept": "application/json",
                                   "Referer": f"https://series.naver.com/novel/detail.series?productNo={product_no}"})
        ub = "https://series.naver.com" + pre + "v2/posts?pageId=" + urllib.parse.quote(pid) + "&nextSize=5"
        s2, b2 = get(ub, hdr2, timeout=25, tries=2)
        print(f"    GET v2/posts → HTTP {s2} ({len(b2) if b2 else 0} chars)")
        if s2 == 200 and b2:
            try:
                j2 = json.loads(b2)
                r2 = j2.get("result") or {}
                ps = r2.get("posts") or []
                print(f"    rootPostCount={r2.get('rootPostCount')} postCount={r2.get('postCount')} posts={len(ps)} pagination={r2.get('pagination')}")
                if ps:
                    p0 = ps[0]
                    print("    第1条 keys:", list(p0.keys()))
                    print("    第1条:", json.dumps({k: p0.get(k) for k in ("id", "body", "createdAt", "childPostCount")},
                                                   ensure_ascii=False)[:300],
                          "user=", (p0.get("createdBy") or {}).get("name"),
                          "reactions=", json.dumps(p0.get("reactions"), ensure_ascii=False)[:200])
            except Exception as ex:
                print("    解析失败:", ex, b2[:200])
        print("[fast] Naver 快速路径完成（不再下载 wcc JS）")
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

    # 详情页引用的 JS 里找 한줄평 / 评论相关接口（评论可能是异步加载的）
    js_urls = re.findall(r'<script[^>]+src="([^"]+\.js[^"]*)"', h)
    print(f"    详情页 JS 文件数: {len(js_urls)}")
    js_ctx = []
    for s in js_urls[:15]:
        u = s if s.startswith("http") else ("https://series.naver.com" + (s if s.startswith("/") else "/" + s))
        st2, js = get(u, NAVER_HDRS, timeout=30, tries=1)
        if st2 == 200 and js:
            for kw in ("한줄평", "review", "comment"):
                for m in list(re.finditer(kw, js, re.I))[:2]:
                    js_ctx.append(f"[{kw}] {js[max(0, m.start()-120):m.start()+170].replace(chr(10), ' ')}")
        time.sleep(0.15)
    print("    JS 里的评论/한줄평 线索（最多 18 段）：")
    seen = set()
    for x in js_ctx:
        k = x[:70]
        if k in seen:
            continue
        seen.add(k)
        print("      ---", x[:320])
        if len(seen) >= 18:
            break

    # 猜 Naver 评论/한줄평 常见地址（看是不是异步接口）
    b = "https://series.naver.com/novel"
    guesses = [
        ("reviewList.series", f"{b}/reviewList.series?productNo={product_no}"),
        ("review.series", f"{b}/review.series?productNo={product_no}"),
        ("commentList.series", f"{b}/commentList.series?productNo={product_no}"),
        ("comment.series", f"{b}/comment.series?productNo={product_no}"),
        ("detail&tab=review", f"{b}/detail.series?productNo={product_no}&tab=review"),
        ("detail&tab=comment", f"{b}/detail.series?productNo={product_no}&tab=comment"),
    ]
    print("    Naver 评论地址试探：")
    for tag, u in guesses:
        st3, b3 = get(u, NAVER_HDRS, timeout=25, tries=1)
        head = re.sub(r"\s+", " ", (b3 or ""))[:120]
        print(f"      {tag} → HTTP {st3} ({len(b3) if b3 else 0} chars) {head}")
        time.sleep(0.2)

    # --- Naver 真正的评论区是嵌入的 WebtoonCommonComment 组件（groupId: novel_xxxx / api.prefixUrl: /comment/api/community/）---
    mw = re.search(r"groupId:\s*['\"]([^'\"]+)['\"]\s*,\s*pageId:\s*['\"]([^'\"]+)['\"]", h)
    if not mw:
        print("    没找到 WebtoonCommonComment 的 groupId/pageId 配置")
        return
    gid, pid = mw.group(1), mw.group(2)
    iw = h.find("WebtoonCommonComment")
    if iw >= 0:
        print("    [Naver] 页面里 WebtoonCommonComment 配置原文（截 1300 字）：")
        print("      ", re.sub(r"\s+", " ", h[max(0, iw - 200):iw + 1100])[:1300])
    pre = re.search(r"prefixUrl:\s*['\"]([^'\"]+)['\"]", h)
    pre = pre.group(1) if pre else "/comment/api/community/"
    tick = re.search(r"Service-Ticket-Id['\"]?\s*:\s*['\"]([^'\"]+)['\"]", h)
    tick = tick.group(1) if tick else "series_novel"
    print(f"    评论区组件配置: groupId={gid}  pageId={pid}  prefixUrl={pre}  Service-Ticket-Id={tick}")
    wjs = ""
    for src in re.findall(r'[\'"](https?://ssl\.pstatic\.net/static/wcc/[^\'"]+\.js[^\'"]*)[\'"]', h):
        stw, jw = get(src, NAVER_HDRS, timeout=30, tries=2)
        print(f"    wcc 组件 JS {src[:90]} → HTTP {stw} ({len(jw) if jw else 0} chars)")
        if stw == 200 and jw:
            wjs = jw
            # 所有 v1/... 接口路径
            v1s = sorted(set(re.findall(r'v1/[A-Za-z0-9_/\-]+', jw)))
            print("      wcc JS 里所有 v1/ 接口路径:", " | ".join(v1s[:60]))
            # 上一轮已确认：v1/content/TITLE/list 是“作品搜索/列表”接口(类 t_ 的 list/listByQuery)，不是评论接口。
            # 评论(帖子)应在 v1/page/{pageId}/posts... 或 v1/post-feed/page/{pageId} 这一类。列出所有 page/post 相关端点：
            print("      wcc JS 里所有 v1/page... 端点构造（±280 字，最多 24 段）：")
            for m3 in list(re.finditer(r"v1/page", jw))[:24]:
                print("      >>>", jw[max(0, m3.start() - 160):m3.start() + 280].replace("\n", " "))
            print("      wcc JS 里 post-feed 相关（±220 字，最多 12 段）：")
            for m3 in list(re.finditer(r"post-feed", jw))[:12]:
                print("      >>>", jw[max(0, m3.start() - 120):m3.start() + 220].replace("\n", " "))
            # 关键：组件里调用 pagePostFeeds / topPosts 时传的对象 → 就是 post-feed 接口的真实 query 参数
            print("      wcc JS 里 pagePostFeeds / topPosts 的调用处（±420 字，最多 10 段）：")
            n_pf = 0
            for m3 in re.finditer(r"pagePostFeeds|topPosts", jw):
                print("      >>>", jw[max(0, m3.start() - 420):m3.start() + 420].replace("\n", " "))
                n_pf += 1
                if n_pf >= 10:
                    break
            print("      wcc JS 里 sort: / sortType: / filter: 出现处（±170 字，最多 14 段）：")
            n_st = 0
            for m3 in re.finditer(r"sortType:|sort:|filter:", jw):
                print("      >>>", jw[max(0, m3.start() - 170):m3.start() + 170].replace("\n", " "))
                n_st += 1
                if n_st >= 14:
                    break
            # 组件真正在用的评论客户端是 t.post.xxx(...)（上轮看到 post.topPosts({pageId, count}) 和 post.childPosts({postId, sort:"oldest", ...}, {prevSize,nextSize})）
            print("      wcc JS 里 .post.xxx( 调用处（组件真实调用的评论接口 + 参数，最多 18 段）：")
            n_pc = 0
            for m3 in re.finditer(r"\.post\.[A-Za-z]+\(", jw):
                print("      >>>", jw[max(0, m3.start() - 260):m3.start() + 300].replace("\n", " "))
                n_pc += 1
                if n_pc >= 18:
                    break
            print("      wcc JS 里 childPosts / nextSize / prevSize 出现处（看参数结构，最多 10 段）：")
            n_cp = 0
            for m3 in re.finditer(r"childPosts|nextSize|prevSize", jw):
                print("      >>>", jw[max(0, m3.start() - 420):m3.start() + 420].replace("\n", " "))
                n_cp += 1
                if n_cp >= 10:
                    break
            break
    base = "https://series.naver.com" + pre
    hdr = dict(NAVER_HDRS, **{"Service-Ticket-Id": tick, "Accept": "application/json",
                              "Referer": f"https://series.naver.com/novel/detail.series?productNo={product_no}"})
    g = urllib.parse.quote(gid)
    p = urllib.parse.quote(pid)
    # 上轮已从 wcc JS 确认：组件真实的评论列表 = post.list → GET {prefix}v2/posts?{query}
    #   post.list({pageId, displayBlindCommentAsService:false, prevSize:0, nextSize:commentPageSize, [sort], [cursor]})
    #   回复 = post.childPosts → GET {prefix}v2/post/{postId}/child-posts?{postId 以外的参数}
    pu = urllib.parse.quote(pid)
    v2 = base + "v2/posts"
    q0 = f"pageId={pu}&displayBlindCommentAsService=false&prevSize=0&nextSize=20"
    api_tries = [
        ("v1/page/{pageId}", base + f"v1/page/{pu}"),
        ("top-posts?count=20", base + f"v1/page/{pu}/top-posts?count=20"),
        ("v2/posts?pageId&displayBlindCommentAsService=false&prevSize=0&nextSize=20", v2 + "?" + q0),
        ("v2/posts?…&sort=recent", v2 + "?" + q0 + "&sort=recent"),
        ("v2/posts?…&sort=oldest", v2 + "?" + q0 + "&sort=oldest"),
        ("v2/posts?…&sort=newest", v2 + "?" + q0 + "&sort=newest"),
        ("v2/posts?…&sort=like", v2 + "?" + q0 + "&sort=like"),
        ("v2/posts?…&sort=RECENT", v2 + "?" + q0 + "&sort=RECENT"),
        ("v2/posts?pageId&nextSize=20（精简）", v2 + f"?pageId={pu}&nextSize=20"),
        ("v2/posts?pageId（最精简）", v2 + f"?pageId={pu}"),
    ]
    print("    Naver 评论接口试探（组件真实用 post.list → v2/posts）：")
    first_post = None
    for tag, u in api_tries:
        st3, b3 = get(u, hdr, timeout=20, tries=1)
        print(f"      {tag} → HTTP {st3} ({len(b3) if b3 else 0} chars) {(b3 or '')[:520].replace(chr(10), ' ')}")
        if st3 == 200 and b3 and "v2/posts" in u and first_post is None:
            try:
                j = json.loads(b3)
                res = j.get("result") if isinstance(j, dict) else None
                cand = []
                if isinstance(res, dict):
                    for vv in res.values():
                        if isinstance(vv, list) and vv and isinstance(vv[0], dict):
                            cand = vv
                            break
                    if not cand and isinstance(res.get("post"), dict):
                        cand = [res["post"]]
                for it in cand[:1]:
                    first_post = it.get("id") or it.get("postId") or it.get("post_id")
                    print("      → 第一条帖子的字段:", list(it.keys())[:25])
            except Exception as ex:
                print("      （解析 v2/posts 返回失败:", ex, "）")
        time.sleep(0.25)
    if first_post:
        cu = base + f"v2/post/{first_post}/child-posts?prevSize=0&nextSize=20&sort=oldest&displayBlindCommentAsService=false"
        st4, b4 = get(cu, hdr, timeout=20, tries=1)
        print(f"      v2/post/{first_post}/child-posts → HTTP {st4} ({len(b4) if b4 else 0} chars) {(b4 or '')[:520].replace(chr(10), ' ')}")


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--kakao", default="", help="KakaoPage 的 series_id 数字 或 作品链接（page.kakao.com/content/123456）；留空自动从 books.json 找")
    ap.add_argument("--single", default="", help="KakaoPage 第一话 product_id（singleid；留空自动从 overview/HTML 找）")
    ap.add_argument("--naver", default="", help="Naver 的 productNo 数字 或 作品链接（...productNo=123456）；留空自动从 books.json 找")
    ap.add_argument("--books", default="books.json")
    ap.add_argument("--only", choices=["kakao", "naver"], default=None)
    a = ap.parse_args()
    k, n = parse_kakao_id(a.kakao), parse_naver_no(a.naver)
    if not k or not n:
        ak, an = find_ids_from_books(a.books)
        k = k or ak
        n = n or an
    k, n = parse_kakao_id(k), parse_naver_no(n)
    print(f"[probe] Kakao={k or '(没找到)'}  Naver={n or '(没找到)'}")
    if a.only != "naver":
        if k:
            probe_kakao(k, a.single)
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
