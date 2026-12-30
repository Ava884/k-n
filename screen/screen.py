#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一站式脚本：抓候选 → 规则粗筛 → 生成审核页 review.html

  python3 screen/screen.py --count 30 --period WEEKLY --out review.html

做的事：
  ① 从 Ridi「판타지 웹소설」榜单接口取候选（跳过 books.json 已收录 + seen_ids.json 抓过的）
  ② 逐本抓 评分分布 + 低分评论（按评分从低到高）
  ③ 调 node 跑 filter_rules.mjs 规则引擎（v1.4）
  ④ 顺手查每本书在 Naver Series / KakaoPage 有没有同名作品（按书名+作者匹配）、抓两家的评分和评论区，并预填中文书名
     （screen/zh_hints.json 里的人工译名优先，没有的用免费翻译接口粗翻）
  ⑤ 查作者的其他作品（言情 / 19禁 分类 → 标红 / 标黄，收 降为待定）
  ⑥ 把结果写成一张可点击的审核页 review.html（蓝色「Ridi 直达 ↗」+ 中文译名 / 其它平台 / 衍生 填写区 + 保留/删除按钮
     + 回收站 / 搁置区），审完在页面里导出 books.json / books.js / reviewed.json

  --recheck N：把档案里最近抓过的 N 本重新按完整候选审一遍（上一轮没审完 / 审核页过期时用），不算新候选
  --decisions：审核决定记录 reviewed.json（导出书库时一并下载、上传到仓库根目录；点过「删除」的才进回收站）
"""
import argparse
import html
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
API = "https://api.ridibooks.com"
HDRS = {
    "User-Agent": UA,
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "application/json",
    "Origin": "https://ridibooks.com",
    "Referer": "https://ridibooks.com/",
}
KST = timezone(timedelta(hours=9))


# ============================ 一、抓取 ============================

def raw_get(url, timeout=30):
    """两级抓取：① 标准库直连 → ② curl_cffi（浏览器 TLS 指纹）。两级都失败时把每一级的原因都带上。"""
    errs = []
    try:
        req = urllib.request.Request(url, headers=HDRS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
        if txt.lstrip().startswith("{"):
            return txt
        errs.append("直连返回的不是 JSON（可能被 Cloudflare 拦截）")
    except Exception as e:
        errs.append(f"直连: {e}")
    try:
        from curl_cffi import requests as creq  # type: ignore
        r = creq.get(url, headers=HDRS, impersonate="chrome", timeout=timeout)
        if r.status_code == 200 and r.text.lstrip().startswith("{"):
            return r.text
        errs.append(f"curl_cffi HTTP {r.status_code}")
    except Exception as e:
        errs.append(f"curl_cffi: {e}")
    raise RuntimeError("两级抓取都失败 → " + " | ".join(errs))


def http_json(url, tries=3, timeout=30):
    last = None
    for t in range(tries):
        try:
            return json.loads(raw_get(url, timeout=timeout))
        except Exception as e:  # Cloudflare 拦截 / 网络抖动 → 重试
            last = e
            time.sleep(1.0 + t * 1.5)
    raise RuntimeError(f"请求失败: {url} → {last}")


def norm_title(t):
    return re.sub(r"[\s\W_]+", "", str(t or "")).lower()


# 平台连通性保险丝：某个平台连续失败 3 次（多半是被限流 / 封了），本轮后面直接跳过它。
# 不然每本书都要干等几轮超时，20 本就能把工作流 20 分钟的上限耗光，整轮白跑（实测有过跑 25 分钟的）。
# Naver / KakaoPage 的搜索、评论、评分、作者核查都走这里；Ridi 不受影响。
PLAT_FUSE_LIMIT = 3
PLAT_FUSE = {"KakaoPage": 0, "NaverSeries": 0}   # 连续失败次数
PLAT_DOWN = set()                                # 本轮已放弃的平台
_PLAT_HOSTS = (("bff-page.kakao.com", "KakaoPage"), ("page.kakao.com", "KakaoPage"), ("series.naver.com", "NaverSeries"))


class PlatformDown(RuntimeError):
    """本轮已放弃该平台（调用方按普通请求失败处理即可）。"""


def plat_of_url(url):
    host = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    return next((name for h, name in _PLAT_HOSTS if host == h or host.endswith("." + h)), "")


def _plat_check(url):
    """该平台本轮已放弃 → 立刻抛错，不再发请求、不再重试。"""
    name = plat_of_url(url)
    if name in PLAT_DOWN:
        raise PlatformDown(f"{name} 本轮已放弃（连续失败 {PLAT_FUSE_LIMIT} 次）")
    return name


def _plat_result(url, ok, err=None):
    """记一次该平台的成功 / 失败；连续失败到上限就放弃它，后面不再请求。
       单本资源的 4xx（404 下架、400 参数错）说明平台是通的，不算故障、也不计入连续失败。"""
    name = plat_of_url(url)
    if not name:
        return
    if not ok and isinstance(err, urllib.error.HTTPError) and err.code < 500 and err.code not in (403, 429):
        ok = True
    if ok:
        PLAT_FUSE[name] = 0
        return
    PLAT_FUSE[name] += 1
    if PLAT_FUSE[name] >= PLAT_FUSE_LIMIT and name not in PLAT_DOWN:
        PLAT_DOWN.add(name)
        print(f"  ! {name} 连续失败 {PLAT_FUSE[name]} 次，本轮后面不再请求它（搜索 / 评论 / 评分 / 作者核查都跳过）")


def plain_get(url, headers=None, timeout=20):
    """普通 GET 取文本（Naver / KakaoPage 搜索、翻译接口用）：只走标准库，失败直接抛，不走 curl_cffi 兜底。"""
    _plat_check(url)
    req = urllib.request.Request(url, headers={**HDRS, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
    except Exception as e:
        _plat_result(url, False, e)
        raise
    _plat_result(url, True)
    return body


def split_names(s):
    """作者字段可能是 'A,B' / 'A · B' / '글 A, 그림 B'：拆成归一化后的名字集合。"""
    out = set()
    for p in re.split(r"[,，·/|]", str(s or "")):
        p = re.sub(r"^(글|그림|원작|작화)\s*:?\s*", "", p.strip()).strip()
        if p:
            out.add(norm_title(p))
    return out - {""}


def author_in(authors, names):
    """候选的作者里，有没有一个出现在另一平台的作者串里。"""
    mine = split_names("，".join(authors or []))
    return bool(mine) and bool(mine & split_names(names))


def title_close(a, b):
    """两边书名算不算「同一个名字」：去掉版本标记后相同，或一方比另一方只多 ≤4 个字（웹툰 / 외전 这类尾巴）。
       只拿来滤掉搜索顺带带出来的无关作品；预勾选仍然要书名、作者都严格对上。"""
    x, y = norm_title(strip_edition_tags(a)), norm_title(strip_edition_tags(b))
    short, long_ = sorted((x, y), key=len)
    return len(short) >= 4 and short in long_ and len(long_) - len(short) <= 4


# 搜索结果里同一本书常有好几个上架版本，标题里带这种标记：
#   [단행본] = 单行本（电子书 / 纸质书版，是衍生，不是小说连载页）   [독점] = Naver 独家连载版（就是小说本身）
#   [완결] [연재] [세트] [합본] [개정판] 也只是版本标记，不影响书名
EDITION_TAG_RE = re.compile(r"[\[\(（【]\s*(단행본|독점|완결|연재|개정판|개정|합본|세트|무료|신간)\s*[\]\)）】]")


def strip_edition_tags(t):
    """去掉标题里的版本标记，剩下的才是书名本身。"""
    return EDITION_TAG_RE.sub(" ", str(t or ""))


def same_title(a, b):
    return norm_title(strip_edition_tags(a)) == norm_title(strip_edition_tags(b))


def edition_kind(raw_title, author=""):
    """这条搜索结果是小说连载本身（novel）、单行本（book）还是漫画改编（webtoon）：
       署名里有 그림 / 웹툰 / 작화 的是漫画版（例如网漫的单行本 '웹툰·그림 O / 원작 X'），标题带 [단행본] 的是单行本，其余当小说。"""
    if re.search(r"그림|웹툰|작화", str(author or "")):
        return "webtoon"
    if "단행본" in str(raw_title or ""):
        return "book"
    return "novel"


def hit_flags(raw_title, title, author, authors):
    """(书名相同, 作者对得上)：exact = 两者都成立。"""
    return same_title(raw_title, title), author_in(authors, author)


KAKAO_HDRS = {"Origin": "https://page.kakao.com", "Referer": "https://page.kakao.com/"}
NAVER_SEARCH = "https://series.naver.com/search/search.series?t=novel&q={q}"
NAVER_DETAIL = "https://series.naver.com/novel/detail.series?productNo={no}"
KAKAO_SEARCH = "https://bff-page.kakao.com/api/gateway/api/v2/search/series?keyword={q}&page=0&size={size}"
KAKAO_KIND = {"웹소설": "novel", "웹툰": "webtoon", "책": "book"}
DERIV_NAME = {"webtoon": "漫画", "book": "韩版电子书"}


def naver_search(q):
    """Naver Series 小说搜索页 → [{product_no, title, author}]。按书名找同名作品、按笔名找作者的作品都用它。"""
    page = plain_get(NAVER_SEARCH.format(q=urllib.parse.quote(q)))
    out = []
    for block in re.findall(r"<li[^>]*>([\s\S]*?)</li>", page):
        m = re.search(r'href="/novel/detail\.series\?productNo=(\d+)"[^>]*class="[^"]*N=a:nov\.title[^"]*"[^>]*>([\s\S]*?)</a>', block)
        if not m:
            continue
        au = re.search(r'<span class="author">([\s\S]*?)</span>', block)
        out.append({"product_no": m.group(1),
                    "title": re.sub(r"\s*\(총.*$", "", html.unescape(re.sub(r"<[^>]+>", "", m.group(2)))).strip(),
                    "author": html.unescape(re.sub(r"<[^>]+>", "", au.group(1))).strip() if au else ""})
    return out


def kakao_search(q, size=10):
    """KakaoPage 搜索接口 → 系列列表（一次搜全部类别：小说 / 网页漫画 / 书籍）。"""
    j = json.loads(plain_get(KAKAO_SEARCH.format(q=urllib.parse.quote(q), size=size), headers=KAKAO_HDRS))
    return (j.get("result") or {}).get("list") or []


def match_naver(title, authors):
    """Naver Series 搜索同名小说 → [{platform,url,title,author,kind,exact,tmatch,amatch}]。
       kind: novel = 小说连载页（可当其它平台链接）/ book = 单行本 / webtoon = 漫画版；exact = 书名相同且作者对得上。"""
    hits = []
    for it in naver_search(title):
        ht, ha = it["title"], it["author"]
        if not ht or not title_close(ht, title):  # 搜索会顺带带出别的书，名字对不上的不列
            continue
        tmatch, amatch = hit_flags(ht, title, ha, authors)
        hits.append({"platform": "NaverSeries", "url": NAVER_DETAIL.format(no=it["product_no"]),
                     "title": ht, "author": ha, "kind": edition_kind(ht, ha), "exact": tmatch and amatch,
                     "tmatch": tmatch, "amatch": amatch})
    return hits


def match_kakao(title, authors):
    hits = []
    for it in kakao_search(title):
        kind = KAKAO_KIND.get(it.get("category"))
        if not kind or it.get("type") != "SERIES" or not it.get("series_id"):
            continue
        ht, ha = str(it.get("title") or "").strip(), str(it.get("authors") or "").strip()
        if not title_close(ht, title):  # 搜索会顺带带出别的书，名字对不上的不列
            continue
        # Kakao 把单行本也放在 웹소설 类目里卖，标题带 [단행본]；책 类目里署名有 그림 / 웹툰 的其实是漫画的单行本
        if kind == "novel":
            kind = edition_kind(ht, ha)
        elif kind == "book" and edition_kind(ht, ha) == "webtoon":
            kind = "webtoon"
        tmatch, amatch = hit_flags(ht, title, ha, authors)
        hits.append({"platform": "KakaoPage", "kind": kind, "url": f"https://page.kakao.com/content/{it['series_id']}",
                     "title": ht, "author": ha, "exact": tmatch and amatch, "tmatch": tmatch, "amatch": amatch})
    return hits


# ---------- 作者历史作品核查（按作者→其他作品；只查 待定/收/优先收 的候选） ----------
ROMANCE_CAT_RE = re.compile(
    r"로맨스|로판|로맨스\s*판타지|비엘|백합|오메가버스|BL(?![a-zA-Z])|GL(?![a-zA-Z])|言情|耽美|纯爱", re.I)
NAVER_AUTHOR_DETAIL_MAX = 4   # Naver 作者其他作品最多点进去几部（拿分类/年龄）
RIDI_AUTHOR_LIMIT = 20   # 实测 Ridi 作者作品接口 limit 最大只接 20（30/50 会 400）


def _plain_get_retry(url, headers=None, tries=2, timeout=15):
    """Naver / Kakao 直连偶发超时：详情页用的小重试（失败最后仍抛出，由调用方跳过）。"""
    last = None
    for k in range(tries):
        try:
            return plain_get(url, headers=headers, timeout=timeout)
        except PlatformDown:
            raise
        except Exception as ex:
            last = ex
            time.sleep(0.8 + k)
    raise last if last else RuntimeError("请求失败")


def _naver_detail_meta(product_no):
    """Naver Series 作品详情页 → (分类名列表, 是否 19세/成人)。"""
    h = naver_detail_html(product_no)
    m = re.search(r'<ul class="end_info[^"]*"[\s\S]*?</ul>\s*</li>\s*</ul>', h)
    seg = m.group(0) if m else ""
    cats = []
    for g in re.findall(r'categoryTypeCode=genre&genreCode=\d+"[^>]*>([^<]+)</a>', seg):
        name = html.unescape(g).strip()
        if name and name not in cats:
            cats.append(name)
    adult = bool(re.search(r"19세|성인|청소년\s*이용\s*불가|연령\s*제한", seg))
    return cats, adult


def _naver_author_works(author):
    """按笔名搜 Naver Series 小说，只留作者完全是这个笔名的 → [{platform, title, url, cats, adult}]（前几部点进去拿分类）。"""
    na = norm_title(author)
    lst, n_detail, detail_fail, detail_broken = [], 0, 0, False
    for it in naver_search(author):
        if norm_title(it["author"]) != na or not it["title"]:
            continue
        cats, adult = [], False
        if n_detail < NAVER_AUTHOR_DETAIL_MAX and not detail_broken:
            try:
                cats, adult = _naver_detail_meta(it["product_no"])
                detail_fail = 0
            except PlatformDown:
                raise
            except Exception as ex:
                detail_fail += 1
                if detail_fail >= 2:
                    detail_broken = True
                print(f"  ! 作者历史：Naver 详情 {it['product_no']} 抓取失败（分类未查）: {ex}")
            n_detail += 1
            time.sleep(0.25)
        lst.append({"platform": "NaverSeries", "title": it["title"], "url": NAVER_DETAIL.format(no=it["product_no"]),
                    "cats": cats, "adult": adult})
    return lst


def _kakao_author_works(author):
    """按笔名搜 KakaoPage 系列 → 该作者的小说 / 书籍类作品（结果自带 category / sub_category）。"""
    na = norm_title(author)
    out = []
    for it in kakao_search(author, size=30):
        if it.get("type") != "SERIES" or not it.get("series_id") or str(it.get("category") or "") == "웹툰":
            continue
        names = [norm_title(x) for x in re.split(r"[,/、]", str(it.get("authors") or "")) if x.strip()]
        if na and na not in names:
            continue
        cats = [str(it.get(k) or "").strip() for k in ("category", "sub_category")]
        cats = [x for x in cats if x and x != "웹소설"]
        adult = bool(it.get("adult") or it.get("is_adult") or it.get("adult_only")
                     or str(it.get("age_grade") or "") in ("19", "19+", "19세"))
        if not adult and re.search(r"19세|성인|19\+", str(it.get("title") or "")):
            adult = True
        out.append({"platform": "KakaoPage", "title": str(it.get("title") or "").strip(),
                    "url": f"https://page.kakao.com/content/{it['series_id']}", "cats": cats, "adult": adult})
    return out


def _ridi_author_works(author_ids, cache):
    """Ridi 作者页接口（按 authorId，精确）→ 该作者的作品列表（原样缓存，调用方按候选排除自身）。"""
    out = []
    for aid in author_ids or []:
        key = str(aid)
        if key not in cache:
            try:
                j = http_json(f"{API}/v2/authors/{key}/books?limit={RIDI_AUTHOR_LIMIT}")
                cache[key] = ((j.get("data") or {}).get("items") or [])
            except Exception as ex:
                print(f"  ! 作者历史：Ridi 作者 {key} 其他作品抓取失败（跳过）: {ex}")
                cache[key] = []
        for it in cache[key]:
            if not isinstance(it, dict):
                continue
            cats = [str(c.get("name") or "").strip() for c in (it.get("categories") or [])
                    if isinstance(c, dict) and c.get("name")]
            ser = it.get("serial") if isinstance(it.get("serial"), dict) else {}
            style = it.get("style") if isinstance(it.get("style"), dict) else {}
            try:
                rc = sum(int(x.get("count") or 0) for x in (it.get("ratings") or []) if isinstance(x, dict))
            except Exception:
                rc = 0
            out.append({"platform": "RidiBooks", "book_id": str(it.get("bookId") or ""),
                        "title": str(it.get("title") or it.get("webTitle") or "").strip(),
                        "url": f"https://ridibooks.com/books/{it.get('bookId')}",
                        "cats": cats, "adult": bool(it.get("adultsOnly")),
                        # 下面几个字段用于「同一作品挑主版本」：作品名（不含 1화/1권）、版式、是否套装、评分人数
                        "work_title": str(ser.get("title") or "").strip(),
                        "layout": str(style.get("layout") or ""),
                        "set": bool(it.get("set")),
                        "rating_count": rc})
    return out


def _ridi_best_edition(book, cache):
    """同一作品在 Ridi 常有多个版本（연재판 1화 / 单行本 1권 / 套装）：
       到作者作品列表里找作品名（serial.title）相同的其它版本，挑评分人数最多的那本当主版（评论最多、最能判断）。
       返回 (best_book 或 None, 其它版本链接列表)；当前候选已是最多时不换，只把别的版本作为链接挂出去。"""
    authors = book.get("authors") or []
    aids = [str(a.get("author_id") or a.get("authorId")) for a in authors
            if (a.get("author_id") or a.get("authorId"))]
    if not aids:
        return None, []
    serial = book.get("serial") if isinstance(book.get("serial"), dict) else {}
    wt = base_title(serial.get("title") or book.get("title") or "")
    if not wt:
        return None, []
    cand_id = str(book.get("book_id") or "")
    cur_rc = rating_count(book)
    group = []
    for w in _ridi_author_works(aids, cache):
        if w.get("set") or not w.get("book_id"):
            continue
        wb = base_title(w.get("work_title") or w.get("title") or "")
        if wb == wt:
            group.append(w)
    if not group:
        return None, []
    group.sort(key=lambda w: -int(w.get("rating_count") or 0))
    best = group[0]
    best_id = str(best.get("book_id") or "")
    if best_id == cand_id or int(best.get("rating_count") or 0) <= cur_rc:
        alts = [{"title": w["title"], "url": w["url"], "is_set": False}
                for w in group if str(w.get("book_id")) != cand_id]
        return None, alts
    try:
        nb = book_from_detail(http_json(f"{API}/v2/books/{best_id}"), best_id,
                              publish_date=str(book.get("publication_date") or "")[:10])
        if not nb.get("title"):
            raise RuntimeError("详情里没有书名")
    except Exception as ex:
        print(f"  ! 换主版本失败（{book.get('title')} → {best.get('title')} #{best_id}）: {ex}")
        return None, []
    alts = [{"title": w["title"], "url": w["url"], "is_set": False}
            for w in group if str(w.get("book_id")) not in (cand_id, best_id)]
    alts.insert(0, {"title": str(book.get("title") or "").strip(),
                    "url": f"https://ridibooks.com/books/{cand_id}", "is_set": False})
    return nb, alts


def _author_work_base(t):
    """作者其他作品的组键：剥掉 Ridi 作者作品列表里的尾部「1화 / 1권 / 2부」（同一作品会按 화/권 各列一条）。"""
    s = re.sub(r"\s*\d+\s*(?:화|권|부|편)\s*$", "", str(t or "")).strip()
    return base_title(s) or norm_title(s)


def _other_works(works, cand):
    """去重 + 去掉候选本身（同 Ridi 书号 / 同版本组书名），返回该作者的其他作品。"""
    cand_id = str(cand.get("ridi_id") or "")
    cand_base = base_title(cand.get("title_ko"))
    groups, order = {}, []
    for w in works or []:
        t = str(w.get("title") or "").strip()
        if not t:
            continue
        if w.get("platform") == "RidiBooks" and str(w.get("book_id") or "") == cand_id:
            continue
        bt = _author_work_base(t)
        if not bt or (cand_base and bt == cand_base):
            continue
        k = str(w.get("platform") or "") + "|" + bt
        if k not in groups:
            clean_t = re.sub(r"\s*\d+\s*(?:화|권)\s*$", "", t).strip() or t
            groups[k] = {"platform": w.get("platform") or "", "title": clean_t, "url": w.get("url") or "",
                         "cats": list(dict.fromkeys(w.get("cats") or [])), "adult": bool(w.get("adult"))}
            order.append(k)
        else:
            g = groups[k]
            g["cats"] = list(dict.fromkeys((g.get("cats") or []) + (w.get("cats") or [])))
            g["adult"] = bool(g.get("adult") or w.get("adult"))
    return [groups[k] for k in order]


def _author_work_flag(w):
    """red=言情/BL/GL 分类；yellow=仅 19禁（非言情）；unknown=没拿到分类。"""
    cats = " ".join(w.get("cats") or [])
    if ROMANCE_CAT_RE.search(cats):
        return "red"
    if w.get("adult"):
        return "yellow"
    if not cats:
        return "unknown"
    return "ok"


def author_check(cands, items, dropped_plats=()):
    """只查 待定/收/优先收 候选的作者其他作品：
       其他作品分类含 言情/BL/GL → level=red（收/优先收 降为待定）；仅 19禁 非言情 → level=yellow（只提示）。
       结果写到 cand['author_history']；被降级的 item 里留 verdict_before_author。
       Naver / KakaoPage 走平台保险丝（连续失败就整轮放弃），同一个笔名只查一次。"""
    blocked = set(dropped_plats or ())
    ridi_cache, cache = {}, {"NaverSeries": {}, "KakaoPage": {}}
    stats = {"red": 0, "yellow": 0, "clean": 0, "none": 0}
    for c, s in zip(cands, items or []):
        if not isinstance(s, dict) or s.get("verdict") not in ("收", "优先收", "待定"):
            continue
        authors = [str(x) for x in (c.get("authors") or []) if str(x).strip()]
        works = _ridi_author_works(c.get("author_ids") or [], ridi_cache)
        for name in authors[:1]:
            for plat, fn in (("NaverSeries", _naver_author_works), ("KakaoPage", _kakao_author_works)):
                if plat in blocked or plat in PLAT_DOWN:
                    continue
                if name not in cache[plat]:
                    try:
                        cache[plat][name] = fn(name)[:12]
                    except PlatformDown:
                        cache[plat][name] = []
                    except Exception as ex:
                        print(f"  ! 作者历史：{plat} 搜作者「{name}」失败（跳过）: {ex}")
                        cache[plat][name] = []
                    time.sleep(0.3)
                works += cache[plat].get(name) or []

        others = _other_works(works, c)
        for w in others:
            w["flag"] = _author_work_flag(w)
        reds = [w for w in others if w["flag"] == "red"]
        yellows = [w for w in others if w["flag"] == "yellow"]
        level = "red" if reds else ("yellow" if yellows else ("clean" if others else "none"))
        c["author_history"] = {"level": level, "works": others[:16], "red": len(reds), "yellow": len(yellows)}
        stats[level] += 1
        if level == "red":
            bad = "、".join(f"{w['platform']}《{w['title']}》({'/'.join(w.get('cats') or []) or '言情'})" for w in reds[:3])
            print(f"  ! [作者历史] {c.get('title_ko')}（{'/'.join(authors)}）：其他作品有言情/R19 → {bad}")
            if s.get("verdict") in ("收", "优先收"):
                old = s.get("verdict")
                s["verdict_before_author"] = old
                s["tier_before_author"] = s.get("tier")
                s["verdict"] = "待定"
                s["tier"] = "作者历史作品"
                s["code"] = "A-作者言情前科"
                s["reason"] = (f"作者其他作品含言情/R19 作品（{bad}）→ 由「{old}」降为待定；"
                               f"原判定：{old}·{s.get('code') or ''} {s.get('reason') or ''}").strip()
        elif level == "yellow":
            print(f"  · [作者历史] {c.get('title_ko')}：其他作品有 19禁（非言情分类，仅提示）")
    print(f"[author] 作者历史核查 {sum(stats.values())} 位：言情前科标红 {stats['red']}、仅 19禁 标黄 {stats['yellow']}、"
          f"干净 {stats['clean']}、没查到 {stats['none']}")
    return stats


def _mt_google(text):
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=ko&tl=zh-CN&dt=t&q="
           + urllib.parse.quote(text))
    segs = json.loads(plain_get(url, timeout=15))[0] or []
    return "".join(str(s[0]) for s in segs if s and s[0]).strip()


def _mt_mymemory(text):
    url = ("https://api.mymemory.translated.net/get?q=" + urllib.parse.quote(text)
           + "&langpair=ko|zh-CN")
    j = json.loads(plain_get(url, timeout=15))
    return html.unescape(str(((j.get("responseData") or {}).get("translatedText")) or "")).strip()


MT_FUSE_LIMIT = 2   # 连续几个书名两个接口都翻译失败（多半是接口不通）就停


def auto_translate(titles):
    """免费翻译把韩文书名粗翻成中文（只作预填，审核时可改）：先 Google gtx，失败再 MyMemory 兜底。
       返回 {韩文书名: 中文}；任何一条失败都只是跳过；连续 MT_FUSE_LIMIT 条都失败就停（接口不通时每条要干等 30 秒）。"""
    out = {}
    cnt = {"google": 0, "mymemory": 0}
    streak = 0
    for i, t in enumerate(titles):
        got = ""
        try:
            got = _mt_google(t)
            if got:
                cnt["google"] += 1
        except Exception as e:
            print(f"  ! 机器翻译(Google)失败，换 MyMemory: {t} → {e}")
        if not got:
            try:
                got = _mt_mymemory(t)
                if got:
                    cnt["mymemory"] += 1
            except Exception as e:
                print(f"  ! 机器翻译(MyMemory)也失败（跳过）: {t} → {e}")
        if not got:
            streak += 1
            if streak >= MT_FUSE_LIMIT:
                print(f"  ! 机器翻译连续 {streak} 个书名失败（接口多半不通），剩下 {len(titles) - i - 1} 本不再翻译")
                break
            continue
        streak = 0
        if got.strip().lower() != str(t).strip().lower():
            out[t] = got
        time.sleep(0.2)
    if titles:
        print(f"[mt] 机器翻译成功 {len(out)}/{len(titles)}（Google {cnt['google']}、MyMemory {cnt['mymemory']}）")
    return out


def load_zh_hints(here):
    """人工预填的中文译名：screen/zh_hints.json → {ridi书号 或 韩文书名: 中文}（优先于机器翻译；文件不存在就当空）。
       按书名写的条目换个版本书号变了也还能用。"""
    p = Path(here) / "zh_hints.json"
    if not p.exists():
        return {}
    try:
        return {str(k): str(v) for k, v in json.loads(p.read_text(encoding="utf-8")).items() if v}
    except Exception as e:
        print(f"[warn] zh_hints.json 读不出来，当作没有预填: {e}")
        return {}


def load_vocab(here):
    """飞书字段选项词表 screen/vocab.json（Sync from Feishu 生成）：
       {derivatives:[…], platforms:[…], platform_hosts:{平台:[域名…]}}。飞书里加了选项，同步一次这里就跟着变；没有文件就当空。"""
    p = Path(here) / "vocab.json"
    if not p.exists():
        return {}
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        return j if isinstance(j, dict) else {}
    except Exception as e:
        print(f"[warn] vocab.json 读不出来，当作没有词表: {e}")
        return {}


def book_from_detail(j, bid, publish_date=""):
    """单本详情接口 /v2/books/{id} → 榜单接口同款的 book 字典（重审用）。两边字段名不一样，这里做映射。
       详情接口只给汇总评分 rating{score,count}（没有 1~5 星分布），记在 rating_agg 里，
       由 to_candidate 在没有分布时兜底使用 —— 否则评分会退化成「只用抓到的低分评论算平均」，新书会被算成 2 分。
       publish_date 传档案里记的出版日（和上一轮审核页一致）；没传就用详情里的上架日 registeredAt。"""
    d = j.get("data") or {}
    md = d.get("metadata") or {}
    title = str(md.get("seriesTitle") or "").strip()
    reg = str(md.get("registeredAt") or "")
    intro = [html.unescape(re.sub(r"<[^>]+>", " ", str(x.get("html") or ""))).strip()
             for x in ((d.get("content") or {}).get("descriptions") or [])
             if isinstance(x, dict) and x.get("type") == "intro"]
    rt = d.get("rating") or {}
    agg = {"count": int(rt.get("count") or 0), "score": float(rt.get("score") or 0)} if rt.get("count") else None
    cover = (md.get("cover") or {}).get("url") or ""
    return {"book_id": bid, "title": title, "authors": d.get("authors") or [], "categories": d.get("categories") or [],
            "publisher": {"name": (md.get("publisher") or {}).get("name") or ""},
            "publication_date": publish_date or (f"{reg[:4]}-{reg[4:6]}-{reg[6:8]}" if len(reg) >= 8 else ""),
            "introduction": {"description": "\n".join(x for x in intro if x)},
            "serial": {"title": title, "total": md.get("seriesOpenedNonTrialCount"),
                       "completion": bool(md.get("seriesIsComplete"))},
            "set": bool(md.get("isSetBook")), "ratings": [], "rating_agg": agg, "cover": cover}


# 同一作品的不同版本/套装标记：只剥这些（개정판 | 진혼기 → 진혼기）。
# 不剥 외전 / 시즌 N —— 那是外传、续集，算另一部作品，不能并进主版。
VERSION_TOKEN_RE = re.compile(r"개정판|초판|합본|세트|재출간|복간|완결판|구판|\d+\s*권|전\s*\d+\s*권", re.I)
REISSUE_TITLE_RE = re.compile(r"개정판|초판|합본|세트|재출간|복간|완결판|구판", re.I)


def base_title(t):
    """版本组键：归一化书名后再剥掉版本/套装词，用来把同名不同版本并成一组。"""
    return norm_title(VERSION_TOKEN_RE.sub(" ", str(t or "")))


def books_index(data):
    """书库条目 → (Ridi 书号集合, 归一化书名集合, 版本组键集合)。"""
    ids, titles, bases = set(), set(), set()
    for b in (data or []):
        for u in ([b.get("url")] + list(b.get("urls") or [])):
            if not u:
                continue
            m = re.search(r"ridibooks\.com/(?:library/)?books/(\d+)", str(u))
            if m:
                ids.add(m.group(1))
        nt = norm_title(b.get("title_ko"))
        if nt:
            titles.add(nt)
        nb = base_title(b.get("title_ko"))
        if nb:
            bases.add(nb)
    return ids, titles, bases


def load_books(books_path):
    """读书库文件：顶层是数组，或 {"books": [...]} 也认；文件不存在返回 []。"""
    p = Path(books_path) if books_path else None
    if not p or not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else (data.get("books") or [])


def known_from_books(books_path):
    """现有书库（books.json）已收录的 Ridi 书号 + 韩文书名 + 版本组键（防跨平台、跨版本重复）。"""
    return books_index(load_books(books_path))


def load_state(path):
    """读状态文件（还是 screen/seen_ids.json 那一个文件，老格式只有 ids 也能读）。
       ids     : 抓过的 Ridi 书号（去重用）
       archive : 候选档案（回收站）：ridi书号 → 书名/作者/链接/抓取时状态/日期/判定
       watch   : 在库连载书的复评基线：ridi书号 → 上次抽检的低分占比/差评数/日期
       文件坏了（上传时截断之类）就直接停：这个文件是过去所有审核记录的唯一存档，不能当空的继续跑、再把它覆盖掉。"""
    st = {"ids": [], "archive": {}, "watch": {}}
    p = Path(path) if path else None
    if p and p.exists():
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
            st["ids"] = list(j.get("ids") or [])
            st["archive"] = dict(j.get("archive") or {})
            st["watch"] = dict(j.get("watch") or {})
        except Exception as e:
            sys.exit(f"[error] 状态文件 {p} 读不出来（不是合法 JSON，可能上传时损坏）：{e}\n"
                     "         为了不把整份档案覆盖掉，本轮已停止。请先在 GitHub 上把这个文件恢复成上一版再跑。")
    return st


def compact_author(ah):
    """档案里的作者历史快照只留被标记（言情 / 19禁）的作品和计数：没被标记的作品列表回收站里用不上，
       却占了这个文件一大半体积。旧档案里的完整快照读出来照样能显示。"""
    if not isinstance(ah, dict):
        return None
    works = [w for w in (ah.get("works") or []) if isinstance(w, dict)]
    return {"level": ah.get("level"), "red": int(ah.get("red") or 0), "yellow": int(ah.get("yellow") or 0),
            "others": ah.get("others", sum(1 for w in works if w.get("flag") not in ("red", "yellow"))),
            "works": [w for w in works if w.get("flag") in ("red", "yellow")][:8]}


def save_state(path, st):
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    archive = {}
    for key, e in (st.get("archive") or {}).items():
        if not isinstance(e, dict):
            continue
        e.pop("platform", None)                     # 键名里已经带平台（ridi:书号），这个字段没人读
        if "author" in e:
            e["author"] = compact_author(e["author"])
        archive[key] = e
    out = {"updated_at": datetime.now(KST).strftime("%Y-%m-%d"),
           "ids": list(dict.fromkeys(st.get("ids") or []))[-3000:],
           "archive": archive,
           "watch": st.get("watch") or {}}
    p.write_text(json.dumps(out, ensure_ascii=False, indent=0), encoding="utf-8")


def fetch_bestsellers(period, offset, limit=50):
    url = (f"{API}/v2/bestsellers?category_includes=1750&limit={limit}"
           f"&period={period}&only_rent_available=0&offset={offset}")
    j = http_json(url)
    items = (j.get("data") or {}).get("items") or []
    return [it.get("book") for it in items if it.get("book")]


def dist_to_stats(dist):
    """Ridi 的 ratings 分布 [{rating:1..5, count}] → (count, avg)"""
    if not dist:
        return 0, None
    m = {int(d.get("rating")): int(d.get("count") or 0) for d in dist if d.get("rating")}
    cnt = sum(m.values())
    if cnt <= 0:
        return 0, None
    s = sum(k * m.get(k, 0) for k in range(1, 6))
    return cnt, round(s / cnt, 3)


def fetch_reviews(book_id, pages=2, recent_pages=1, like_pages=1, per_page=20, sleep_s=0.25):
    """抓评论：低分差评（sort=rating_asc，默认 2 页=40 条）+ 最新评论（sort=recent，默认 1 页=20 条）
    + 高赞评论（sort=like，默认 1 页=20 条；高赞多为有内容的实评，信息量高）。
    同一条评论（reviewId 相同）只留一次；summary 取第 1 页返回的全量评分分布。"""
    out, summary, seen_rid = [], {}, set()

    def pull(sort, page):
        j = http_json(f"{API}/v2/books/{book_id}/reviews?limit={per_page}&sort={sort}&page={page}")
        d = j.get("data") or {}
        for r in (d.get("reviews") or []):
            rid = r.get("reviewId")
            if rid is not None:
                if rid in seen_rid:
                    continue
                seen_rid.add(rid)
            text = (r.get("content") or "").strip()
            if not text:
                continue
            out.append({"text": text, "likes": int(r.get("likeCount") or 0),
                        "rating": r.get("rating"), "sort": sort})
        return d

    for sort, n in (("rating_asc", pages), ("recent", recent_pages), ("like", like_pages)):
        for page in range(1, max(0, n) + 1):
            d = pull(sort, page)
            if page == 1 and not summary:
                summary = d.get("summary") or {}
            if not (d.get("pagination") or {}).get("hasMore"):
                break
            time.sleep(sleep_s)
    return out, summary


# ---------------- 跨平台评论（KakaoPage / Naver Series） ----------------
# 两家都是免登录网页评论区，2026-12 实测：
#  KakaoPage: POST bff-page.kakao.com/api/gateway/api/v8/store/community/list/comment，必须 form-urlencoded
#             （发 JSON 一律 400 api_common_fail）；body: seriesid / page / sort_opt(latest|like，缺省 like)
#             + 翻页游标 last_comment_uid / last_like_count / last_created_dt（只传 page 会返回同一页）。
#  Naver:     作品详情页里 WebtoonCommonComment 配置给出 pageId=novel_<contentsNo>，
#             GET series.naver.com/comment/api/community/v2/posts?pageId=…[&cursor=…]（头 Service-Ticket-Id: series_novel），
#             pagination.next 当 cursor（要 URL-encode）；回复在 v2/post/{id}/child-posts。

KAKAO_COMMENT_API = "https://bff-page.kakao.com/api/gateway/api/v8/store/community/list/comment"
NAVER_COMMENT_API = "https://series.naver.com/comment/api/community/"


def _platform_req(url, headers=None, form_data=None, timeout=15, tries=2):
    """跨平台评论接口的小请求器：form_data 非空 → POST form-urlencoded，否则 GET；返回解析后的 JSON。
       走平台保险丝：该平台本轮已放弃就直接失败，不重试（原来是 3 次 × 25 秒，平台一卡整轮都拖死）。"""
    last = None
    for t in range(tries):
        _plat_check(url)
        try:
            hdrs = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
            body = None
            if form_data is not None:
                hdrs["Content-Type"] = "application/x-www-form-urlencoded"
                body = urllib.parse.urlencode({k: v for k, v in form_data.items() if v is not None}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=hdrs, method=("POST" if body is not None else "GET"))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            _plat_result(url, True)
            return j
        except Exception as e:
            last = e
            time.sleep(1.0 + t * 1.0)
    _plat_result(url, False, last)
    raise RuntimeError(f"请求失败 {url[:90]} → {last}")


def fetch_kakao_comments(series_id, sort="latest", max_pages=1, sleep_s=0.3):
    """抓 KakaoPage 整部作品的评论（不带 singleid = 作品级评论，不是单话评论）。
       sort: latest（최신순）| like（좋아요순）。返回 (items, total_count)。
       item: {platform:'kakao', sort, text, likes, replies, is_best, title(话名), date, uid}"""
    sid = int(series_id)
    kh = {"Origin": "https://page.kakao.com", "Referer": f"https://page.kakao.com/content/{sid}"}
    items, seen, total = [], set(), 0
    cursor, page = {}, 0
    for _ in range(max(0, max_pages)):
        payload = {"seriesid": sid, "page": page, "sort_opt": sort, **cursor}
        j = _platform_req(KAKAO_COMMENT_API, kh, form_data=payload)
        cl = j.get("comment_list") or []
        total = int(j.get("total_count") or total or 0)
        if not cl:
            break
        new_n = 0
        for c in cl:
            uid = c.get("comment_uid")
            if uid in seen:
                continue
            seen.add(uid)
            text = str(c.get("comment") or "").strip()
            if not text:
                continue
            new_n += 1
            items.append({"platform": "kakao", "sort": sort, "text": text,
                          "likes": int(c.get("like_count") or 0), "replies": int(c.get("reply_count") or 0),
                          "is_best": bool(c.get("is_best")), "title": str(c.get("title") or "").strip(),
                          "date": str(c.get("create_dt") or "")[:10], "uid": uid})
        if not new_n or j.get("is_end"):
            break
        last = cl[-1]
        dt = str(last.get("create_dt") or "")
        if "T" in dt:  # "2020-02-11T06:39:30+09:00" → "2020-02-11 06:39:30"（KST，和页面 getNextPageParam 一致）
            dt = dt[:19].replace("T", " ")
        cursor = {"last_comment_uid": last.get("comment_uid"), "last_like_count": last.get("like_count"),
                  "last_created_dt": dt}
        page += 1
        time.sleep(sleep_s)
    return items, total


def _naver_post_item(p):
    text = str(p.get("body") or "").strip()
    if not text:
        return None
    likes = dislikes = 0
    for rx in (p.get("reactions") or []):
        for em in (rx.get("emotions") or []):
            eid = em.get("emotionId")
            if eid == "like":
                likes += int(em.get("count") or 0)
            elif eid == "dislike":
                dislikes += int(em.get("count") or 0)
    try:
        date = datetime.fromtimestamp(int(p.get("createdAt")) / 1000, KST).strftime("%Y-%m-%d")
    except Exception:
        date = ""
    return {"platform": "naver", "sort": "newest", "text": text, "likes": likes, "dislikes": dislikes,
            "replies": int(p.get("childPostCount") or 0), "title": "", "date": date, "uid": p.get("id")}


_naver_detail_cache = {}


def naver_detail_html(product_no):
    """Naver 作品详情页。同一本一轮里要看 2~3 次（评分、评论区的 pageId、作者核查的分类），只抓一次缓存起来：
       少发请求就少被 Naver 限流，每本也省 3 秒左右。"""
    if product_no not in _naver_detail_cache:
        _naver_detail_cache[product_no] = _plain_get_retry(
            NAVER_DETAIL.format(no=product_no), headers={"Referer": "https://series.naver.com/"})
    return _naver_detail_cache[product_no]


def fetch_naver_comments(product_no, max_pages=1, with_replies=True, sleep_s=0.25):
    """抓 Naver Series 作品主页评论区（v2/posts，最新在前，cursor 翻页）。
       返回 (items, root_post_count)。item: {platform:'naver', sort:'newest', text, likes, dislikes, replies, date, uid, reply_texts?}"""
    detail_url = NAVER_DETAIL.format(no=product_no)
    det = naver_detail_html(product_no)
    m = re.search(r"groupId:\s*['\"](novel_\d+)['\"]\s*,\s*pageId:\s*['\"](novel_\d+)['\"]", det)
    if not m:
        raise RuntimeError("Naver 详情页里没找到评论区 pageId（WebtoonCommonComment）")
    pid = m.group(2)  # novel_<contentsNo>
    tick = re.search(r"Service-Ticket-Id['\"]?\s*:\s*['\"]([^'\"]+)['\"]", det)
    hdr = {"Service-Ticket-Id": tick.group(1) if tick else "series_novel", "Referer": detail_url}
    base = NAVER_COMMENT_API + "v2/posts?pageId=" + urllib.parse.quote(pid)
    items, seen, total, cursor = [], set(), 0, None
    for _ in range(max(0, max_pages)):
        url = base + ("&cursor=" + urllib.parse.quote(cursor, safe="") if cursor else "")
        j = _platform_req(url, hdr)
        if j.get("status") != "success":
            break
        r = j.get("result") or {}
        total = int(r.get("rootPostCount") or r.get("postCount") or total or 0)
        for p in (r.get("posts") or []):
            it = _naver_post_item(p)
            if it and it["uid"] not in seen:
                seen.add(it["uid"])
                items.append(it)
        cursor = (r.get("pagination") or {}).get("next")
        if not cursor:
            break
        time.sleep(sleep_s)
    if with_replies:
        for it in items:
            if not it.get("replies"):
                continue
            try:
                rj = _platform_req(NAVER_COMMENT_API + f"v2/post/{it['uid']}/child-posts"
                                   "?prevSize=0&nextSize=20&sort=oldest&displayBlindCommentAsService=false", hdr)
                rp = (rj.get("result") or {}).get("posts") or []
                it["reply_texts"] = [str(x.get("body") or "").strip() for x in rp
                                     if str(x.get("body") or "").strip()][:3]
            except Exception:
                pass
            time.sleep(sleep_s)
    return items, total


def _find_dict_with(obj, keys):
    """递归找第一个同时包含 keys 的 dict（overview JSON 层级很深用）。"""
    if isinstance(obj, dict):
        if all(k in obj for k in keys):
            return obj
        for v in obj.values():
            r = _find_dict_with(v, keys)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_dict_with(v, keys)
            if r:
                return r
    return None


def fetch_kakao_rating(series_id):
    """KakaoPage 作品评分：overview 里的 rating_sum / rating_count（10 分制）。
       返回 {platform:'kakao', avg, scale:10, count} 或 None（抓不到不影响主流程）。"""
    sid = int(series_id)
    j = _platform_req(f"https://bff-page.kakao.com/api/gateway/api/v1/content/overview?series_id={sid}",
                      {"Origin": "https://page.kakao.com", "Referer": f"https://page.kakao.com/content/{sid}"})
    sp = _find_dict_with(j, ["rating_sum", "rating_count"]) or {}
    try:
        rs = float(sp.get("rating_sum") or 0)
        rc = int(sp.get("rating_count") or 0)
    except Exception:
        return None
    if rc <= 0 or rs <= 0:
        return None
    return {"platform": "kakao", "avg": round(rs / rc, 2), "scale": 10, "count": rc}


def fetch_naver_rating(product_no):
    """Naver Series 作品评分：详情页 div.score_area 里的 <em>9.9</em>（10 分制；页面不公开评分人数 → count=0，
       rules 里按 crossMaxWeight 封顶折算）。返回 {platform:'naver', avg, scale:10, count:0} 或 None。"""
    det = naver_detail_html(product_no)
    m = re.search(r'class="score_area"[\s\S]{0,400}?<em>\s*([\d.]+)\s*</em>', det)
    if not m:
        return None
    try:
        avg = float(m.group(1))
    except Exception:
        return None
    if avg <= 0:
        return None
    return {"platform": "naver", "avg": avg, "scale": 10, "count": 0}


def dist_list(summary):
    """评论接口 summary.buyerRatingDistribution → [1~5 星人数]；没有或格式不对返回 None。"""
    dist = (summary or {}).get("buyerRatingDistribution")
    try:
        if isinstance(dist, list) and dist:
            if isinstance(dist[0], dict):
                m = {int(d.get("rating") or 0): int(d.get("count") or 0) for d in dist}
                return [m.get(k, 0) for k in range(1, 6)]
            if len(dist) == 5:
                return [int(x or 0) for x in dist]
    except Exception:
        pass
    return None


def low_share(vals):
    """[1~5 星人数] → 1~2 星占比(%)，没人评过返回 None。"""
    tot = sum(vals)
    return round((vals[0] + vals[1]) * 100 / tot, 1) if tot else None


def _rating_count(book):
    """榜单条目自带的评分人数（ratings 分布各档相加）。"""
    try:
        return sum(int(x.get("count") or 0) for x in (book.get("ratings") or []) if isinstance(x, dict))
    except Exception:
        return 0


def rating_count(book):
    """一本书的评分人数：榜单条目看 ratings 分布，详情接口看汇总 rating_agg。"""
    return _rating_count(book) or int(((book.get("rating_agg") or {}).get("count")) or 0)


def to_candidate(book, rank, reviews, summary, alt_versions=None, hits=None, zh="", zh_src=""):
    bid = str(book.get("book_id"))
    cats = [c.get("name") for c in (book.get("categories") or []) if c.get("name")]
    cat_path = " > ".join([c for c in cats if c != "판타지 웹소설"]) or "판타지 웹소설"
    intro = book.get("introduction") or {}
    desc = (intro.get("description") or "").strip() if isinstance(intro, dict) else ""
    vals = dist_list(summary)
    count, avg = dist_to_stats(book.get("ratings"))
    agg = book.get("rating_agg") or {}
    if not count and agg.get("count") and agg.get("score"):
        count, avg = int(agg["count"]), round(float(agg["score"]), 3)
    if not count and vals:
        # 分布列表非空但可能全是 0（没人打分 / 接口把计数隐藏了）：总数为 0 时不能拿来当除数
        total = sum(vals)
        if total > 0:
            count, avg = total, round(sum((i + 1) * n for i, n in enumerate(vals)) / total, 3)
    ratings = []
    if count and avg is not None:
        ratings.append({"platform": "ridi", "avg": avg, "scale": 5, "count": count, "dist": vals, "primary": True})
    serial = book.get("serial") or {}
    authors = [a.get("name") for a in (book.get("authors") or []) if a.get("name")]
    author_ids = [str(a.get("author_id") or a.get("authorId")) for a in (book.get("authors") or [])
                  if (a.get("author_id") or a.get("authorId"))]
    # 封面：Ridi 图床的直链（img.ridicdn.net）。榜单接口给 cover{large,small}，重审的 book_from_detail 给 metadata.cover.url（字符串）；
    # 连载书优先用 series 封面（榜单里 cover 是第 1 卷的，系列封面才是读者认识的那张）
    sc = serial.get("cover") or {}
    bc = book.get("cover") or {}
    cover = ((sc.get("large") if isinstance(sc, dict) else "") or
             (bc.get("large") if isinstance(bc, dict) else (bc or "")) or "")
    return {
        "id": bid,
        "ridi_id": bid,
        "url": f"https://ridibooks.com/books/{bid}",
        "rank": rank,
        "title_ko": (serial.get("title") or book.get("title") or "").strip(),
        "authors": authors,
        "author_ids": author_ids,
        "category": cat_path,
        "publish_date": str(book.get("publication_date") or "")[:10],
        "description": desc,
        "episodes": serial.get("total"),
        "completed": serial.get("completion"),
        "ratings": ratings,
        "reviews": reviews,
        "alt_versions": alt_versions or [],
        # 审核页填写区要用：其它平台的同名作品（自动匹配）、预填的中文译名（manual = zh_hints.json，mt = 机器翻译）
        "platform_hits": hits or [],
        # 跨平台评论补抓（KakaoPage / Naver Series 网页评论区，同名且作者对得上的才抓；空 = 没抓到/没匹配）
        "platform_reviews": {},
        "title_zh_hint": zh or "",
        "hint_src": zh_src or "",
        # 封面直链（导出书库时带进 books.json；没有就留空，网站不显示）
        "cover": str(cover or ""),
    }


def _version_rank(book, title):
    """同版本组内排序：非套装 > 非修订版 > 评分人数多。最大者当主版。"""
    return (0 if book.get("set") else 1,
            0 if REISSUE_TITLE_RE.search(title or "") else 1,
            _rating_count(book))


def _version_brief(book, title):
    bid = str(book.get("book_id"))
    return {"title": title, "url": f"https://ridibooks.com/books/{bid}", "is_set": bool(book.get("set"))}


def collect_candidates(a):
    known, known_titles, known_bases = known_from_books(a.books)
    state = load_state(a.seen)
    seen = set(state["ids"])
    skip = known | seen
    picked, rank, offset, empty_pages = [], a.offset, a.offset, 0
    by_base = {}
    skipped_known = skipped_ongoing = skipped_set = skipped_ver = 0

    while len(picked) < a.count and empty_pages < 2 and offset < 600:
        books = fetch_bestsellers(a.period, offset)
        if not books:
            break
        got_new = 0
        for b in books:
            rank += 1
            bid = str(b.get("book_id"))
            serial = b.get("serial") or {}
            title = (serial.get("title") or b.get("title") or "").strip()
            if bid in skip:
                skipped_known += 1
                continue
            nb = base_title(title) or norm_title(title)
            # 已在库（含同名修订版/套装、跨平台同名）→ 跳过
            if nb in known_bases or norm_title(title) in known_titles or norm_title(b.get("title")) in known_titles:
                skipped_ver += 1
                continue
            # 本轮里同一版本组已经出现过 → 只留主版（非套装、单卷、评分人数最多），其余记为「其他版本」
            if nb in by_base:
                e = by_base[nb]
                if bool(b.get("set")) or _version_rank(b, title) <= _version_rank(e["b"], e["title"]):
                    e["alts"].append(_version_brief(b, title))
                    skipped_set += 1 if b.get("set") else 0
                    skipped_ver += 0 if b.get("set") else 1
                    continue
                e["alts"].append(_version_brief(e["b"], e["title"]))
                e.update(b=b, id=bid, title=title, rank=rank)
                continue
            # 这一页里已凑够 count 时，剩下的只用来给同组比选，不再新增候选
            if len(picked) >= a.count:
                continue
            # 默认只抓「已完结」：剧情定型，不会后面突然加女主/变雷而被迫人工下架
            if a.status == "completed" and not serial.get("completion"):
                skipped_ongoing += 1
                continue
            # 套装（전 N권 세트 之类）整包不抓，避免和单卷重复、评论也是整套的
            if b.get("set"):
                skipped_set += 1
                continue
            e = {"b": b, "id": bid, "title": title, "rank": rank, "alts": []}
            picked.append(e)
            by_base[nb] = e
            got_new += 1
        offset += len(books)
        empty_pages = empty_pages + 1 if got_new == 0 else 0
        time.sleep(0.3)

    # 「跳过已收录/已抓过」报本轮真实跳过的本数（原来报的是书库+历史记录的总数，扫 50 本会显示 134）
    if a.count > 0:
        print(f"[fetch] 榜单池扫描到第 {offset} 本，选出 {len(picked)} 本新候选"
              f"（跳过已收录/已抓过 {skipped_known} 本 / 同名版本 {skipped_ver} 本 / 套装 {skipped_set} 本 / 未完结 {skipped_ongoing} 本）")

    # 重审：把档案里最近抓过的 N 本重新按完整候选走一遍（上一轮没审完 / 审核页过期时用，不算新候选）
    new_taken = len(picked)          # 榜单里挑出的新候选数（页面顶部「这页怎么来的」要显示）
    recheck_taken = 0
    superseded = {}                  # 被并掉的档案书号 → 并到哪个书号（同一本书的两个版本 / 两条档案）
    decisions = load_decisions(getattr(a, "decisions", "reviewed.json"))   # 只采信 reviewed.json 里点过删除的；没有文件也不影响
    re_decided = 0                   # 重审时跳过的「已经点过删除 / 保留」的档案书
    if a.recheck > 0:
        arch = state.setdefault("archive", {})
        re_picked, re_by_key = [], {}
        for key, e in sorted(arch.items(), key=lambda kv: ((kv[1] or {}).get("date") or "", kv[0]), reverse=True):
            if len(re_picked) >= a.recheck:
                break
            e = e or {}
            bid = str(e.get("id") or key.split(":")[-1])
            if not bid or bid in known:
                continue
            # 点过「删除」/「保留」的已经审过，不再重审：重审会把它们当成本轮候选，回收站就永远是空的，
            # 删掉的书还会带着「重审」标记一遍遍回到页面上（只重审没决定的 pending）
            if decisions.get(bid) in ("del", "keep"):
                re_decided += 1
                continue
            # 同一本书在档案里可能有两个书号（不同版本各抓过一次）：只重审最近的一条，另一条并进来
            wk = (base_title(e.get("title_ko")) or norm_title(e.get("title_ko")), norm_title((e.get("authors") or [""])[0]))
            if wk in re_by_key:
                if re_by_key[wk] != bid:
                    superseded[bid] = re_by_key[wk]
                    print(f"  · 重审跳过 {bid}：和档案里的 {re_by_key[wk]} 是同一本书（{e.get('title_ko')}），已并成一条")
                continue
            re_by_key[wk] = bid
            try:
                b = book_from_detail(http_json(f"{API}/v2/books/{bid}"), bid, publish_date=e.get("publish_date") or "")
                if not b["title"]:
                    raise RuntimeError("详情里没有书名")
            except Exception as ex:
                print(f"  ! 重审 {bid}：详情抓取失败，改用档案里的基本信息（没有简介）: {ex}")
                b = {"book_id": bid, "title": e.get("title_ko", ""), "authors": [{"name": n} for n in e.get("authors") or []],
                     "categories": [], "publication_date": e.get("publish_date") or "", "introduction": {},
                     "serial": {"title": e.get("title_ko", ""), "total": e.get("episodes"),
                                "completion": bool(e.get("completed"))},
                     "set": False, "ratings": []}
            re_picked.append({"b": b, "id": bid, "title": b["title"], "rank": 0, "alts": [], "prev": e.get("verdict") or ""})
            time.sleep(0.25)
        recheck_taken = len(re_picked)
        print(f"[recheck] 重审最近 {recheck_taken} 本已抓过的" + (f"（跳过 {re_decided} 本已点过删除 / 保留的，它们不重审、删除的进回收站）" if re_decided else ""))
        picked += re_picked

    cands = []
    ridi_ed_cache = {}
    for i, e in enumerate(picked, 1):
        b, rk = e["b"], e["rank"]
        bid = e["id"]
        orig_bid = bid
        # 同一作品常有 연재판(1화) / 单行본(1권) / 套装 多个版本：去作者作品里找同名作品，
        # 挑评分人数最多（评论最多）的那本当主版；不这样做会抓到评论最少的那版，没法判断。
        try:
            best_b, extra_alts = _ridi_best_edition(b, ridi_ed_cache)
        except Exception as ex:
            print(f"  ! 版本比选失败（{e.get('title')}）: {ex}")
            best_b, extra_alts = None, []
        if best_b:
            new_id = str(best_b.get("book_id") or "")
            print(f"  » 主版本换成评论更多的一版：{b.get('title')} (#{orig_bid}, {rating_count(b)} 人) → "
                  f"{best_b.get('title')} (#{new_id}, {rating_count(best_b)} 人)")
            b, bid = best_b, new_id
            e["id"] = new_id
            e["title"] = b.get("title") or e.get("title")
            superseded[orig_bid] = new_id   # 原版本书号也记成已抓过、旧档案条目并掉，免得下轮又出现
        if extra_alts:
            have = {str(x.get("url") or "") for x in (e.get("alts") or [])}
            e["alts"] = list(e.get("alts") or []) + [x for x in extra_alts if str(x.get("url") or "") not in have]
        # 评论：低分差评 40 条 + 最新 20 条；评分人数 <80 的书，低分评论多翻几页直到抓完
        weak = rating_count(b) < 80
        low_pages = max(a.review_pages, a.review_weak_pages) if weak else a.review_pages
        try:
            reviews, summary = fetch_reviews(bid, pages=low_pages, recent_pages=a.review_recent_pages,
                                             like_pages=a.review_like_pages)
        except Exception as ex:
            print(f"  ! {bid} 评论抓取失败，跳过评论: {ex}")
            reviews, summary = [], {}
        c = to_candidate(b, rk, reviews, summary, alt_versions=e["alts"])
        c["prev_verdict"] = e.get("prev", "")
        if decisions.get(str(orig_bid)) == "pending" or decisions.get(str(bid)) == "pending":
            c["prev_pending"] = True
        cands.append(c)
        q = next((x for x in (c.get("ratings") or []) if (x.get("platform") or "ridi") == "ridi"), None)
        n_low = sum(1 for r in reviews if r.get("sort") == "rating_asc")
        n_like = sum(1 for r in reviews if r.get("sort") == "like")
        n_new = len(reviews) - n_low - n_like
        print(f"  [{i:>2}/{len(picked)}] {('#' + str(rk) + ' ') if rk else ''}{c['title_ko']} | {c['category']} | "
              f"{'评分 %.2f/%d人' % (q['avg'], q['count']) if q else '无评分'} | "
              f"评论 {len(reviews)}条(低分{n_low}+最新{n_new}+高赞{n_like}) | {c['publish_date']}"
              + (f" | 另跳过同版 {len(e['alts'])} 个" if e["alts"] else ""))
        time.sleep(0.25)

    # 跨平台同名匹配：每本去 Naver / KakaoPage 各搜一次。两个平台各自走保险丝（plain_get 里记连续失败，
    # 到上限整轮放弃），一个被限流不影响另一个
    if not a.no_cross:
        for i, c in enumerate(cands, 1):
            hits = []
            for name, fn in (("NaverSeries", match_naver), ("KakaoPage", match_kakao)):
                if name in PLAT_DOWN:
                    continue
                try:
                    hits += fn(c["title_ko"], c["authors"])
                except PlatformDown:
                    pass
                except Exception as ex:
                    print(f"  ! [{i}/{len(cands)}] {c['title_ko']} {name} 匹配失败（跳过）: {ex}")
                time.sleep(0.3)
            c["platform_hits"] = hits
            # 跨平台评分（口碑参考）：同名且作者对得上的小说，抓 Naver / KakaoPage 的作品评分加入 ratings
            # （10 分制原样存，filter_rules 里折算成 5 分制、每平台封顶 crossMaxWeight 后计入评分池）
            if hits:
                pra = []
                for h in hits:
                    if h.get("kind") != "novel" or not h.get("exact"):
                        continue
                    try:
                        if h.get("platform") == "KakaoPage" and not any(x.get("platform") == "kakao" for x in pra):
                            mk = re.search(r"/content/(\d+)", h.get("url") or "")
                            if mk:
                                rt = fetch_kakao_rating(mk.group(1))
                                if rt:
                                    pra.append(rt)
                        elif h.get("platform") == "NaverSeries" and not any(x.get("platform") == "naver" for x in pra):
                            mn = re.search(r"productNo=(\d+)", h.get("url") or "")
                            if mn:
                                rt = fetch_naver_rating(mn.group(1))
                                if rt:
                                    pra.append(rt)
                    except Exception as ex:
                        print(f"  ! [{i}/{len(cands)}] {c['title_ko']} {h.get('platform')} 评分抓取失败（跳过）: {ex}")
                    time.sleep(0.2)
                if pra:
                    c.setdefault("ratings", []).extend(pra)
                    print(f"  · {c['title_ko']}：跨平台评分 " + "、".join(
                        f"{x['platform']} {x['avg']}/{x['scale']}" + (f"（{x['count']}人）" if x.get("count") else "（人数未公开）")
                        for x in pra))
            # 跨平台评论补抓：只对「同名且作者对得上」的小说（kind=novel & exact）抓网页评论区
            # （KakaoPage：最新 + 最多赞 各 N 页；Naver：最新 N 页 + 有回复的主帖顺带抓前 3 条回复）
            if getattr(a, "platform_pages", 0) and hits:
                pr = {}
                for h in hits:
                    if h.get("kind") != "novel" or not h.get("exact"):
                        continue
                    try:
                        if h.get("platform") == "KakaoPage" and "kakao" not in pr:
                            mk = re.search(r"/content/(\d+)", h.get("url") or "")
                            if not mk:
                                continue
                            like_items, tot = fetch_kakao_comments(mk.group(1), "like", max_pages=a.platform_pages)
                            latest_items, _ = fetch_kakao_comments(mk.group(1), "latest", max_pages=a.platform_pages)
                            # 「最多赞」和「最新」两个榜单会重复：同一条评论只留一次（按 comment_uid），
                            # 不然页面上会出现「28 条（全站 14 条）」这种对不上的数字，AI 评论包里也会重复
                            seen_uid = {x.get("uid") for x in like_items}
                            latest_items = [x for x in latest_items if x.get("uid") not in seen_uid]
                            pr["kakao"] = {"total": tot, "url": h.get("url"), "like": like_items, "latest": latest_items}
                            print(f"  · {c['title_ko']}：KakaoPage 评论 {len(like_items)}+{len(latest_items)} 条（全站 {tot} 条）")
                        elif h.get("platform") == "NaverSeries" and "naver" not in pr:
                            mn = re.search(r"productNo=(\d+)", h.get("url") or "")
                            if not mn:
                                continue
                            items_n, tot_n = fetch_naver_comments(mn.group(1), max_pages=a.platform_pages)
                            pr["naver"] = {"total": tot_n, "url": h.get("url"), "newest": items_n}
                            print(f"  · {c['title_ko']}：Naver Series 评论 {len(items_n)} 条（主帖 {tot_n} 条）")
                    except Exception as ex:
                        print(f"  ! [{i}/{len(cands)}] {c['title_ko']} {h.get('platform')} 评论抓取失败（跳过）: {ex}")
                    time.sleep(0.2)
                if pr:
                    c["platform_reviews"] = pr

    # 中文译名预填：人工 zh_hints.json 优先（按书号或按书名写都行；换了版本书号变了，按书名写的还能用），
    # 没有的用机器翻译；都只是参考，审核时可改
    hints = load_zh_hints(Path(__file__).resolve().parent)
    by_title = {norm_title(k): v for k, v in hints.items() if not str(k).isdigit()}

    def hint_of(c):
        return hints.get(c["ridi_id"]) or by_title.get(norm_title(c["title_ko"]))
    need = sorted({c["title_ko"] for c in cands if c["title_ko"] and not hint_of(c)})
    mt = auto_translate(need) if (need and not a.no_mt) else {}
    for c in cands:
        h = hint_of(c)
        if h:
            c["title_zh_hint"], c["hint_src"] = h, "manual"
        elif mt.get(c["title_ko"]):
            c["title_zh_hint"], c["hint_src"] = mt[c["title_ko"]], "mt"
        extra = []
        if c["title_zh_hint"]:
            extra.append("译名 " + c["title_zh_hint"] + ("（机器翻译）" if c["hint_src"] == "mt" else ""))
        same = sorted({h["platform"] for h in c["platform_hits"] if h["kind"] == "novel" and h["exact"]})
        if same:
            extra.append("同名 " + "/".join(same))
        if extra:
            print(f"  · {c['title_ko']}：" + "；".join(extra))

    # 这里不落盘：等审核页真正生成后再由 main() 一次性写状态。
    # 原来在这一步就写 ids，规则引擎一旦中途失败，这些书会被记成「抓过」却没进档案 ——
    # 从此既不再当候选、也不出现在回收站。
    return {
        "fetched_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "source": {"platform": "ridi", "category": "1750 판타지 웹소설", "period": a.period, "offset": a.offset,
                   "count": a.count, "new_taken": new_taken, "recheck": a.recheck, "recheck_taken": recheck_taken},
        "candidates": cands,
        "new_ids": [c["ridi_id"] for c in cands],
        "superseded": superseded,   # 被并掉的书号 → 并到哪个书号：这些书号要记成已抓过，旧档案条目并进新条目
        "extra_ids": sorted(superseded),
        "dropped_plats": sorted(PLAT_DOWN),   # 本轮被限流放弃的平台（作者历史核查也跳过它们）
    }


# ============================ 二、生成审核页 ============================

VERDICT_ORDER = {"待定": 0, "优先收": 1, "收": 2, "剔除": 3}
VERDICT_CLASS = {"待定": "v-wait", "优先收": "v-keep", "收": "v-keep", "剔除": "v-drop"}


def esc(s):
    return html.escape(str("" if s is None else s), quote=True)


def flat_evidence(s):
    ev = s.get("evidence") or {}
    out = []
    if isinstance(ev, dict):
        for k, v in ev.items():
            for line in (v if isinstance(v, list) else [v]):
                if line:
                    out.append(str(line))
    return out[:6]


CSS = """
:root{--bg:#f6f7f9;--card:#fff;--line:#e3e6ea;--txt:#1c2430;--sub:#5c6b7a;--blue:#1663d9;--red:#c62828;--green:#1b7f4b;--amber:#9a6700;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.65 "Microsoft YaHei","PingFang SC",system-ui,sans-serif;padding-bottom:calc(var(--barh,55px) + 41px)}
.wrap{max-width:1000px;margin:0 auto;padding:20px 16px 10px}
h1{font-size:22px;margin:0 0 6px}
.lead{color:var(--sub);font-size:14px;margin:0 0 14px}
.tip{background:#fff8e6;border:1px solid #f3dfae;border-radius:8px;padding:10px 12px;font-size:13px;color:#66511a;margin-bottom:14px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
.chip{border:1px solid var(--line);background:#fff;border-radius:999px;padding:4px 12px;font-size:13px;cursor:pointer;color:#334}
.chip.on{background:#1c2430;color:#fff;border-color:#1c2430}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px 10px;margin-bottom:12px}
.card.mark-del{border-color:#e3a5a5;background:#fff7f7}
.card.mark-keep{border-color:#a9d6bb;background:#f5fbf7}
/* 卡片头：序号 | 书名 + 元信息 | 右侧一列（评分 → Ridi 直达 + 保留 / 删除）。按钮放最上面，一进来就能点。
   右栏用 fit-content(62%) 封顶：以前是 auto + 不换行，评分文字一长就把书名那栏挤成一个字宽 */
.head{display:grid;grid-template-columns:26px minmax(0,1fr) fit-content(62%);gap:10px;align-items:start}
.head>*{min-width:0}
.num{width:26px;height:26px;border-radius:50%;background:#e8edf4;color:#42526e;font-size:13px;display:flex;align-items:center;justify-content:center;margin-top:2px}
.tko{font-size:17px;font-weight:700;line-height:1.45}
.sub{color:var(--sub);font-size:13px;margin-top:2px}
.id{font-weight:400;color:#8a97a6;font-size:12px;margin-left:4px}
.badge{display:inline-block;font-size:12px;font-weight:600;border-radius:5px;padding:1px 8px;margin:3px 0 0 6px;vertical-align:2px}
.v-wait{background:#fff1d6;color:#8a5a00}
.v-keep{background:#e6f6ec;color:#1b6b41}
.v-drop{background:#fdecec;color:#b3261e}
.hs{display:flex;flex-direction:column;align-items:flex-end;gap:8px;padding-top:2px;min-width:0;max-width:100%}
.stats{font-size:13px;color:#334;white-space:normal;text-align:right;max-width:100%}
/* 跨平台评分单独一行放在书名下面，不塞在右栏里（塞进去会把书名挤扁） */
.xplat{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;font-size:12.5px;color:var(--sub);margin:8px 0 0 36px}
.xplat .k{color:#8a97a6}
.xp{display:inline-flex;align-items:baseline;gap:4px;border:1px solid var(--line);border-radius:999px;padding:2px 10px;background:#fff;color:#334;max-width:100%}
.xp b{color:var(--txt)}
.xp i{font-style:normal;color:#8a97a6;font-size:12px}
.acts{display:flex;gap:8px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
a.go{color:var(--blue);text-decoration:none;font-weight:600;font-size:13px;background:#eef4ff;border:1px solid #cbdcff;border-radius:7px;padding:6px 11px;white-space:nowrap}
a.go.alt{color:#42526e;background:#f3f4f6;border-color:#d8dde3;font-weight:500}
a.go:visited{color:var(--blue)}
a.go.alt:visited{color:#42526e}
.decide{display:flex;gap:8px}
.btn{border:1px solid var(--line);background:#fff;border-radius:7px;padding:6px 16px;font-size:14px;cursor:pointer;white-space:nowrap}
.btn.keep{border-color:#9fc3a8;color:var(--green)}
.btn.del{border-color:#e6bcbc;color:var(--red)}
.btn.keep.on{background:var(--green);border-color:var(--green);color:#fff}
.btn.del.on{background:var(--red);border-color:var(--red);color:#fff}
.why{font-size:13px;color:#3d4b5c;background:#f4f6f9;border-radius:6px;padding:8px 10px;margin:10px 0 8px}
.why b{color:#1c2430}
/* 评论证据默认折叠：判定理由一行就够看，想细看再展开，卡片短一大截 */
details.evd{margin:0 0 8px}
details.evd summary{cursor:pointer;font-size:12.5px;color:var(--sub);user-select:none}
details.evd summary:hover{color:var(--blue)}
details.evd .ev{margin-top:6px}
.ev{font-size:12.5px;color:#4a5a6a;background:#fbfbfc;border:1px dashed #e1e6ec;border-radius:6px;padding:6px 10px}
.ev div{margin:1px 0}
.ev .k{color:#8a97a6}
.alt-links{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 4px}
/* 填写区：三列对齐 —— 标签 | 勾选项（自动换行） | 手填框。窄屏时手填框挪到勾选项下面 */
.form{border-top:1px dashed var(--line);padding-top:8px;margin-top:8px}
.frow,.zhrow{display:grid;grid-template-columns:4.6em minmax(0,1fr) 240px;gap:6px 12px;align-items:start;margin:6px 0;font-size:13px;color:var(--sub)}
.zhrow{align-items:center}
.frow .k,.zhrow .k{font-weight:600;color:#3d4b5c;padding-top:6px}
.zhrow .k{padding-top:0}
.zhrow .note{font-size:12px;color:#8a97a6}
.zin{width:100%;min-width:0;border:1px solid var(--line);border-radius:7px;padding:5px 10px;font:13px/1.4 "Microsoft YaHei","PingFang SC",system-ui,sans-serif;background:#fff;color:var(--txt)}
.zin:focus{outline:none;border-color:var(--blue);box-shadow:0 0 0 2px rgba(22,99,217,.12)}
.zin::placeholder{color:#9aa5b1}
.zhin{font-size:14px;padding:7px 10px}
.zhin.preset{border-style:dashed;color:#3d4b5c}
.fopts{display:flex;flex-wrap:wrap;gap:6px;min-width:0}
/* 勾选项做成胶囊：勾上的变绿，一眼能看出哪些是默认勾上的 */
.fopt{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--line);border-radius:999px;padding:3px 10px 3px 8px;font-size:13px;color:#334;cursor:pointer;background:#fff;line-height:1.5;max-width:100%}
.fopt:hover{border-color:#b9c3cf}
.fopt:has(input:checked){border-color:#8fc29c;background:#eef8f1}
.fopt input{margin:0;flex:none;accent-color:var(--green)}
.fopt b{color:var(--txt);font-weight:600;white-space:nowrap}
.fopt .sub{color:#8a97a6;font-size:12px}
.fopt a.lk{color:var(--blue);text-decoration:none;font-weight:700}
.foot{display:flex;justify-content:flex-end;gap:8px;margin-top:10px}
/* 手机端：下载下来的 review.html 直接用手机浏览器打开也要能看。
   文字再长都只在卡片内换行，不往外挤（overflow-wrap + min-width:0） */
.tko,.sub,.stats,.why,.ev,.ah,.ai-note,.xplat,.xp,.fopt,.witem,.aibox,.badge{overflow-wrap:anywhere;word-break:break-word}
@media (max-width:820px){
body{padding-bottom:156px;font-size:14.5px}
.wrap{padding:12px 10px 8px}
h1{font-size:20px}
.lead,.tip{font-size:13px}
.card{padding:10px 10px 8px}
.head{grid-template-columns:24px minmax(0,1fr);gap:8px}
.num{width:24px;height:24px}
.tko{font-size:16px}
.badge{margin:2px 0 0 4px;font-size:11.5px}
.hs{grid-column:1 / -1;flex-direction:row;flex-wrap:wrap;align-items:center;justify-content:flex-start;gap:8px;padding-top:0}
.stats{text-align:left}
.acts{justify-content:flex-start}
a.go{padding:8px 12px}
.btn{padding:8px 14px}
.xplat{margin-left:0}
.foot{margin-top:8px}
.foot .decide{display:flex;width:100%;gap:8px}
.foot .btn{flex:1;padding:11px 0;font-size:15px}
.frow,.zhrow{grid-template-columns:4.2em minmax(0,1fr);gap:6px 8px}
.frow .manual-links,.frow .manual-deriv,.zhrow .note{grid-column:2}
.fopt{border-radius:12px;padding:5px 10px 5px 8px;flex-wrap:wrap}
.fopt .sub{white-space:normal}
.airow textarea,.aiin{font-size:12px}
body{padding-bottom:calc(var(--barh,70px) + 14px)}
.chip{padding:5px 11px}
}
.bar{position:fixed;left:0;right:0;bottom:0;background:#1c2430;color:#fff;padding:10px 14px;font-size:14px;box-shadow:0 -2px 10px rgba(0,0,0,.12)}
.bar .in{max-width:1000px;margin:0 auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.bar button{border:0;border-radius:7px;padding:7px 14px;font-size:14px;cursor:pointer}
#copy{background:#4c8dff;color:#fff;font-weight:600}
#export{background:#1b7f4b;color:#fff;font-weight:600}
#bulkkeep{background:#2f3b4d;color:#fff}
/* 「清空标记」会一键抹掉所有标记：挪到最右边、做成空心红字，离「导出」远一点 */
#clr{background:transparent;color:#f3b3b3;border:1px solid #6b3a3a;margin-left:auto}
#clr:hover{background:#3a1f1f}
#ids{color:#ffd68a;font-family:Consolas,monospace;font-size:12.5px;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 手机（放在基础规则后面，同样的选择器后面赢）：工具栏压成一行 —— 「已标删除 N 本」+ 四个短标签按钮
   （长标签用 font-size:0 藏起来、::after 显示短的，复制后的「已复制 ✓」也靠 .copied 换），删除名单有内容时另起一行，
   没有就不占位。原来两列大按钮要占 170~205px，现在 60px 左右 */
@media (max-width:820px){
.bar{padding:8px 10px}
.bar .in{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.bar .in>span:first-child{flex:0 0 auto;font-size:13px;white-space:nowrap}
.bar .lm{display:none}
#ids{flex:0 0 100%;order:9;max-width:100%;white-space:normal;font-size:12px;line-height:1.4}
#ids:empty{display:none}
.bar button{flex:1 1 0;min-width:0;margin:0;padding:9px 2px;font-size:0;line-height:1.3;white-space:nowrap;min-height:40px}
.bar button::after{font-size:13px}
#bulkkeep::after{content:"全保留"}
#export::after{content:"导出书库"}
#copy::after{content:"复制名单"}
#clr::after{content:"清空标记"}
#copy.copied::after{content:"已复制 ✓"}
#clr{margin-left:0}
}
.watchbox{background:#f4f7fb;border:1px solid #d5e0ef;border-radius:10px;padding:10px 14px;margin:0 0 14px;font-size:13.5px}
.watchbox summary{cursor:pointer;font-weight:600;color:#2f4a6b}
.watchbox summary .sub{font-weight:400;display:inline;margin-left:6px}
.wbody{margin-top:10px}
.witem{background:#fff;border:1px solid #e1e8f2;border-radius:8px;padding:9px 12px;margin-bottom:8px}
.witem .ev{margin:6px 0 0}
.recycle{margin-top:22px;border-top:1px dashed #cfd6de;padding-top:12px}
.recycle summary{cursor:pointer;font-size:15px;font-weight:600;color:#334}
.recycle summary .sub{font-weight:400;font-size:12.5px;display:inline;margin-left:6px}
.recycle-list{margin-top:10px}
.card.arc{border-style:dashed;background:#fbfcfd}
.card.arc .tko{font-size:16px}
/* 作者历史作品核查 */
.ah{font-size:13px;border-radius:6px;padding:8px 10px;margin:8px 0}
.ah.red{background:#fdeeee;border:1px solid #f0b9b9;color:#8c1d1d}
.ah.yellow{background:#fff8e6;border:1px solid #f0dba6;color:#7a5a00}
.ah .ahw{margin:4px 0 0;display:flex;flex-wrap:wrap;gap:4px 12px}
.ah .ahw a{color:inherit;text-decoration:underline}
.ah .tag{font-size:12px;opacity:.85}
details.ahd{margin:6px 0;font-size:12.5px;color:var(--sub)}
details.ahd summary{cursor:pointer;user-select:none}
details.ahd .ahw{margin:4px 0 0;display:flex;flex-wrap:wrap;gap:4px 12px}
details.ahd .tag{font-size:12px;color:#8a97a6;margin-left:3px}
details.ahd a{color:#334;text-decoration:underline}
/* AI 评论分析（半自动）：做成悬浮窗贴在底部工具栏上方 —— 翻到页面哪里都能直接复制 / 粘贴 / 解析，不用再回顶部。
   收起时只剩一条标题，点开才展开。底边用 --barh（页面脚本量出来的工具栏实际高度，电脑一行、手机两列还会多一行名单），
   所以永远不会和工具栏叠在一起 */
.aibox{position:fixed;right:16px;bottom:calc(var(--barh,56px) + 10px);z-index:30;max-height:calc(100vh - var(--barh,56px) - 24px);overflow:auto;overscroll-behavior:contain;border:1px solid #d9d2f0;background:#f7f5fd;border-radius:10px;padding:10px 14px;font-size:13.5px;box-shadow:0 8px 28px rgba(28,36,48,.22)}
@supports (height:100dvh){.aibox{max-height:calc(100dvh - var(--barh,56px) - 24px)}}
.aibox[open]{width:min(780px,calc(100% - 32px))}
.aibox:not([open]){width:auto;max-width:calc(100% - 32px)}
/* 标题栏：▸/▾ 箭头 + 标题 + 一句提示 + 右边一个明显的「收起 ✕」（只在展开时出现；手机上尤其需要，光靠点标题不够直观） */
.aibox summary{display:flex;align-items:center;gap:6px;cursor:pointer;font-weight:600;color:#4a3b8c;list-style:none}
.aibox summary::-webkit-details-marker{display:none}
.aibox summary::before{content:"▶";font-size:10px;color:#8a80c0;flex:0 0 auto}
.aibox[open] summary::before{content:"▼"}
.aibox summary .sub{flex:1 1 auto;min-width:0;font-weight:400;color:#6b6490;overflow-wrap:anywhere}
.aix{display:none;flex:0 0 auto;margin-left:auto;padding:4px 12px;border:1px solid #c9c0ea;border-radius:999px;background:#fff;color:#4a3b8c;font-size:12.5px;font-weight:600;white-space:nowrap;user-select:none}
.aibox[open] .aix{display:inline-block}
.aix:hover{background:#efeafb}
.aibody{margin-top:10px;display:flex;flex-direction:column;gap:8px;max-width:100%}
.aibody>div.sub,.aihelp .sub{color:#6b6490;line-height:1.5}
.aihelp{font-weight:400;color:#6b6490}
.aihelp>summary{display:flex;align-items:center;gap:6px;cursor:pointer;user-select:none;font-size:12.5px;list-style:none}
.aihelp>summary::-webkit-details-marker{display:none}
.aihelp>summary::before{content:"▶";font-size:9px;color:#9a92c4}
.aihelp[open]>summary::before{content:"▼"}
.aihelp>summary:hover{color:#4a3b8c}
.aihelp .sub{margin-top:6px}
.aibatch{background:#fff;border:1px solid #e3def2;border-radius:8px;padding:8px 10px}
.aibatch .cap{display:flex;gap:8px;align-items:center;justify-content:space-between;margin-bottom:5px;font-weight:600;color:#3f3470;font-size:13px}
.aibatch .cap>span{min-width:0;overflow-wrap:anywhere}
.aibatch .cap .done{color:#1b7f4b}
.aibatch .cl{color:#6b6490;font-size:12px;margin:-2px 0 5px;line-height:1.45}
.aibatch textarea{width:100%;min-height:44px;font:12px/1.45 Consolas,monospace;border:1px solid var(--line);border-radius:6px;padding:6px 8px;resize:vertical;color:#3a3a3a;background:#fcfcff;box-sizing:border-box}
.btn.mini{padding:4px 10px;font-size:12.5px;border-radius:6px}
.ai-copy{background:#f0edfb;border:1px solid #c9c0ea;color:#4a3b8c;font-family:inherit;font-size:13px;font-weight:600;line-height:1.65;padding:6px 11px;border-radius:7px}
.aiin{width:100%;min-height:84px;font:12.5px/1.5 Consolas,monospace;border:1px solid #c9c0ea;border-radius:7px;padding:8px 10px;resize:vertical;box-sizing:border-box}
.airow{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#ai-parse{background:#4a3b8c;color:#fff;border-color:#4a3b8c}
#aistat{color:#4a3b8c;font-size:12.5px}
.ai-note{margin:8px 0;font-size:13px;background:#f2f7ff;border:1px solid #c9dbf5;border-radius:6px;padding:7px 10px;color:#1f3a5f}
/* 手机（放在上面基础规则的后面，同样的选择器后面赢）：悬浮窗占满宽度、贴着工具栏；收起时只剩一行标题；
   展开后每批只留「第几批 · 几本」+ 按钮，书名清单和评论包正文收起来（手机上直接点按钮复制就行），粘贴框和解析按钮照常 */
@media (max-width:820px){
.aibox{right:8px;padding:8px 10px}
.aibox[open]{width:calc(100% - 16px)}
.aibox:not([open]){max-width:calc(100% - 16px)}
.aibox summary .sub{display:none}
.aix{padding:7px 14px;font-size:13px}
.aibatch .cap{flex-wrap:wrap;gap:6px}
.aibatch .cl,.aibatch textarea{display:none}
.aiin{min-height:56px}
.airow{gap:6px}
}
.ai-note b{color:#12457a}
.ai-note .ev{display:block;margin-top:3px;background:transparent;border:0;padding:0;color:#3b5574}
"""

SCRIPT = r"""
<script>
(function(){
  var KEY='screen-review-v1';
  var st={}; try{ st=JSON.parse(localStorage.getItem(KEY)||'{}'); }catch(e){}
  // 中文译名：审核时手填，存在浏览器里（换页/下次打开还在）；HINT 是 screen/zh_hints.json 带来的预填参考译名
  var ZH_KEY='screen-review-zh-v1';
  var zh={}; try{ zh=JSON.parse(localStorage.getItem(ZH_KEY)||'{}')||{}; }catch(e){ zh={}; }
  var HINT={}; try{ HINT=JSON.parse(document.getElementById('zh-json').textContent)||{}; }catch(e){}
  var mainCards=[].slice.call(document.querySelectorAll('#cands .card'));
  var allCards=[].slice.call(document.querySelectorAll('.card'));
  function save(){ localStorage.setItem(KEY, JSON.stringify(st)); }
  function render(){
    var del=[];
    allCards.forEach(function(c){
      var id=c.dataset.id, v=st[id];
      c.classList.toggle('mark-del', v==='del' && c.dataset.v!=='archive');
      c.classList.toggle('mark-keep', v==='keep');
      c.querySelectorAll('.decide .btn').forEach(function(b){ b.classList.toggle('on', b.dataset.v===v); });
    });
    mainCards.forEach(function(c){
      if(st[c.dataset.id]==='del') del.push(c.dataset.id);
      var an=c.querySelector('.ai-note');
      if(an){
        var r=ai[c.dataset.id];
        if(r){
          an.style.display='';
          an.innerHTML='<b>AI 建议：'+escHtml(r.suggest||'?')+(r.cp?' · '+escHtml(r.cp):'')+'</b>'
            +(r.reason?' — '+escHtml(r.reason):'')
            +((r.evidence&&r.evidence.length)?'<span class="ev">依据：'+r.evidence.map(function(x){return '『'+escHtml(x)+'』';}).join(' ')+'</span>':'')
            +((r.noise&&r.noise.length)?'<span class="ev">AI 认为无信息吐槽：第 '+escHtml(r.noise.join('、'))+' 条</span>':'');
        } else { an.style.display='none'; an.innerHTML=''; }
      }
    });
    document.getElementById('cnt').textContent=del.length;
    var idsEl=document.getElementById('ids');
    idsEl.textContent=del.length? del.join(' 、 '):''; idsEl.title=idsEl.textContent;  // 底栏只显示一截，鼠标悬停看完整名单
  }
  allCards.forEach(function(c){
    c.querySelectorAll('.decide .btn').forEach(function(b){
      b.addEventListener('click', function(){
        var id=c.dataset.id;
        if(st[id]===b.dataset.v) delete st[id]; else st[id]=b.dataset.v;
        save(); render();
      });
    });
  });
  // 中文译名输入框：先用手填过的，没有就用预填参考译名（虚线框，一改就变实线）；输入即保存
  allCards.forEach(function(c){
    var inp=c.querySelector('.zhin'); if(!inp) return;
    var id=c.dataset.id;
    if(zh[id]) inp.value=zh[id];
    else if(HINT[id]&&HINT[id].zh){ inp.value=HINT[id].zh; inp.classList.add('preset'); var n=c.querySelector('.zhrow .note'); if(n) n.textContent=HINT[id].src==='mt'?'机器翻译，可改':'参考译名，可改'; }
    inp.addEventListener('input', function(){
      inp.classList.remove('preset');
      var v=inp.value.trim();
      if(v) zh[id]=v; else delete zh[id];
      try{ localStorage.setItem(ZH_KEY, JSON.stringify(zh)); }catch(e){}
    });
  });
  // 其它平台 / 衍生 的勾选和手填也记在浏览器里：同一本书下次在别的审核页（比如回收站）再出现时，恢复上次的勾法
  var FORM_KEY='screen-review-form-v1';
  var form={}; try{ form=JSON.parse(localStorage.getItem(FORM_KEY)||'{}')||{}; }catch(e){ form={}; }
  function saveForm(){ try{ localStorage.setItem(FORM_KEY, JSON.stringify(form)); }catch(e){} }
  allCards.forEach(function(c){
    var id=c.dataset.id, f=form[id], boxes=[].slice.call(c.querySelectorAll('.plat,.deriv'));
    if(f){
      boxes.forEach(function(x){ if(x.classList.contains('plat')){ if(x.dataset.url in f.chk) x.checked=!!f.chk[x.dataset.url]; } else if(x.dataset.name in f.dv) x.checked=!!f.dv[x.dataset.name]; });
      var ml=c.querySelector('.manual-links'); if(ml&&typeof f.ml==='string') ml.value=f.ml;
      var dm=c.querySelector('.manual-deriv'); if(dm&&typeof f.dm==='string') dm.value=f.dm;
    }
    function touch(){
      // 第一次动这张卡的任意控件时，把整张卡的当前状态拍下来存好（默认勾上的也在内，刷新后不会丢）
      if(!form[id]){
        var s={chk:{}, dv:{}, ml:'', dm:''};
        boxes.forEach(function(x){ if(x.classList.contains('plat')) s.chk[x.dataset.url]=x.checked; else s.dv[x.dataset.name]=x.checked; });
        var ml=c.querySelector('.manual-links'); if(ml) s.ml=ml.value;
        var dm=c.querySelector('.manual-deriv'); if(dm) s.dm=dm.value;
        form[id]=s;
      }
      saveForm();
      return form[id];
    }
    boxes.forEach(function(x){ x.addEventListener('change', function(){
      var s=touch();
      if(x.classList.contains('plat')) s.chk[x.dataset.url]=x.checked; else s.dv[x.dataset.name]=x.checked;
      saveForm();
    }); });
    var ml=c.querySelector('.manual-links'); if(ml) ml.addEventListener('input', function(){ touch().ml=ml.value; saveForm(); });
    var dm=c.querySelector('.manual-deriv'); if(dm) dm.addEventListener('input', function(){ touch().dm=dm.value; saveForm(); });
  });
  document.getElementById('clr').addEventListener('click', function(){
    if(confirm('清空所有标记？')){ st={}; save(); render(); }
  });
  document.getElementById('copy').addEventListener('click', function(){
    var ids=mainCards.filter(function(c){return st[c.dataset.id]==='del';}).map(function(c){return c.dataset.id;});
    if(!ids.length){ alert('还没有标删除的书'); return; }
    copyText('删除：'+ids.join(', '), this);
  });
  var chips=[].slice.call(document.querySelectorAll('.chip'));
  chips.forEach(function(ch){ ch.addEventListener('click', function(){
    chips.forEach(function(x){x.classList.remove('on');}); ch.classList.add('on');
    var f=ch.dataset.f;
    mainCards.forEach(function(c){
      var v=c.dataset.v, mk=st[c.dataset.id], show=true;
      if(f==='wait') show=v==='待定';
      else if(f==='keep') show=(v==='收'||v==='优先收');
      else if(f==='drop') show=v==='剔除';
      else if(f==='undecided') show=!mk;
      else if(f==='del') show=mk==='del';
      else if(f==='nozh') show=!zhOf(c);
      c.style.display=show?'':'none';
    });
  }); });

  // ---- 导出自助：直接把审完的结果并进现有书库，产出新的 books.json / books.js ----
  var LIB=JSON.parse(document.getElementById('lib-json').textContent);
  var CANDS={}; JSON.parse(document.getElementById('cand-json').textContent).forEach(function(c){ CANDS[c.id]=c; });
  var DEC={}; try{ DEC=JSON.parse(document.getElementById('dec-json').textContent||'{}')||{}; }catch(e){ DEC={}; }
  function dl(name, text, type){
    var blob=new Blob([text],{type:type||'application/json;charset=utf-8'});
    var a=document.createElement('a'); a.href=URL.createObjectURL(blob); a.download=name;
    document.body.appendChild(a); a.click();
    setTimeout(function(){ URL.revokeObjectURL(a.href); a.remove(); }, 800);
  }
  // 与 sync.mjs 同一口径：只有「已核实」的书才不在前端 books.js 里带链接（待核实的书要靠链接核实是否真实存在）
  function publicOf(b){
    var o=Object.assign({}, b);
    if(b.verified==='已核实'){ o.url=''; o.urls=[]; }
    return o;
  }
  // 序列化方式照搬 sync.mjs，保证上传后下一轮同步不会产生无意义的 diff
  function booksJs(list){
    return 'window.__BOOKS__ = '+JSON.stringify(list).replace(/</g,'\\u003c').replace(/\u2028/g,'\\u2028').replace(/\u2029/g,'\\u2029')+';\n';
  }
  function normTitle(t){ return String(t||'').replace(/[^\p{L}\p{N}_]+/gu,'').toLowerCase(); }
  function ridiId(u){ var m=/ridibooks\.com\/(?:library\/)?books\/(\d+)/.exec(String(u||'')); return m?m[1]:''; }
  // 这张卡当前的中文译名（输入框里的内容）
  function zhOf(c){ var i=c.querySelector('.zhin'); return i? String(i.value||'').trim() : String(zh[c.dataset.id]||'').trim(); }
  // 与 sync.mjs 的 splitZhNames 同口径：《》包起来的算一个完整译名；其余按 换行 / 、 ／ / 拆，去重
  function splitZh(s){
    var out=[], str=String(s||'').trim(), last=0, m, re=/《([^《》]+)》/g;
    function plain(chunk){ chunk.split(/[\n\r、／/]+/).forEach(function(p){ var x=p.replace(/[《》]/g,'').trim(); if(x&&out.indexOf(x)<0) out.push(x); }); }
    while((m=re.exec(str))!==null){ if(m.index>last) plain(str.slice(last,m.index)); var q=m[1].trim(); if(q&&out.indexOf(q)<0) out.push(q); last=re.lastIndex; }
    if(last<str.length) plain(str.slice(last));
    return out;
  }
  function inputVal(c, sel){ var i=c.querySelector(sel); return i? String(i.value||'').trim() : ''; }
  function checkedUrls(c){ return [].slice.call(c.querySelectorAll('.plat:checked')).map(function(x){ return x.dataset.url; }); }
  function checkedNames(c){ return [].slice.call(c.querySelectorAll('.deriv:checked')).map(function(x){ return x.dataset.name; }); }
  function uniq(a){ var o=[]; a.forEach(function(x){ x=String(x||'').trim(); if(x&&o.indexOf(x)<0) o.push(x); }); return o; }
  function splitList(s){ return uniq(String(s||'').split(/[\n\r、／/，,;；]+/)); }
  function cleanUrl(u){ return String(u||'').replace(/^[《<（(【\[「"'`]+/, '').replace(/[》>）)】\]」"'`。.,，;；]+$/, ''); }
  function parseLinks(s){ return uniq(String(s||'').split(/[\s,，;；]+/).map(cleanUrl)).filter(function(u){ return /^https?:\/\//i.test(u); }); }
  // 链接 → [平台名, 规范链接]；和站点白名单同一口径（kakao / ridi / naver + 两家的分享短链），认不出的返回 null
  // 其它平台按 screen/vocab.json 里的 platform_hosts（平台 → 域名）认：飞书加了新平台，在那里加一行就行
  var HOSTS={}; try{ HOSTS=(JSON.parse(document.getElementById('vocab-json').textContent)||{}).platform_hosts||{}; }catch(e){ HOSTS={}; }
  function platOf(u){
    var s=String(u||'').trim(), m, h, name, hs, i, d;
    if((m=/page\.kakao\.com\/content\/(\d+)/.exec(s))) return ['KakaoPage','https://page.kakao.com/content/'+m[1]];
    if((m=/ridibooks\.com\/(?:library\/)?books\/(\d+)/.exec(s))) return ['RidiBooks','https://ridibooks.com/books/'+m[1]];
    if((m=/series\.naver\.com\/[^\s#]*[?&]productNo=(\d+)/.exec(s))) return ['NaverSeries','https://series.naver.com/novel/detail.series?productNo='+m[1]];
    if(/^https?:\/\/link-page\.kakao\.com\//i.test(s)) return ['KakaoPage', s];
    if(/^https?:\/\/link\.ridi\.com\//i.test(s)) return ['RidiBooks', s];
    if((m=/^https?:\/\/([^\/\s#?]+)/i.exec(s))){
      h=m[1].toLowerCase();
      for(name in HOSTS){ hs=HOSTS[name]||[]; for(i=0;i<hs.length;i++){ d=String(hs[i]||'').toLowerCase(); if(d&&(h===d||h.slice(-(d.length+1))==='.'+d)) return [name, s]; } }
    }
    return null;
  }
  function todayLocal(){
    var d=new Date(), p=function(n){ return String(n).padStart(2,'0'); };
    return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate());
  }
  function exportLib(){
    var kept=allCards.filter(function(c){ return st[c.dataset.id]==='keep'; });
    if(!kept.length && !confirm('还没有标「保留」的书，导出的书库不会有新增。仍要导出？')) return;
    var maxId=0;
    LIB.forEach(function(b){ var m=/^b(\d+)$/.exec(b.id||''); if(m) maxId=Math.max(maxId, parseInt(m[1],10)); });
    // 已经在书库里的（同 Ridi 书号，或同名 —— 与飞书同步「同名视为同一本」的口径一致）不再重复加，
    // 免得回收站里残留的旧「保留」标记把早就收录的书再加一遍
    var libRidi={}, libTitle={};
    LIB.forEach(function(b){
      if(normTitle(b.title_ko)) libTitle[normTitle(b.title_ko)]=1;
      [b.url].concat(b.urls||[]).forEach(function(u){ var r=ridiId(u); if(r) libRidi[r]=1; });
    });
    var today=todayLocal(), added=[], skipped=[], noZh=[], nMulti=0, nDeriv=0;
    kept.forEach(function(c){
      var cd=CANDS[c.dataset.id]||{};
      var r=ridiId(cd.url), nt=normTitle(cd.title_ko);
      if((r&&libRidi[r]) || (nt&&libTitle[nt])){ skipped.push(cd.title_ko||c.dataset.id); return; }
      // 链接 = Ridi 自己的 + 勾选的其它平台 + 手填的，按「平台 + 书号」去重；平台列表跟着链接顺序走（和书库现有条目一致）
      var urls=[], seenK={};
      [cd.url].concat(checkedUrls(c), parseLinks(inputVal(c,'.manual-links'))).forEach(function(u){
        if(!u) return;
        var p=platOf(u); if(!p) return;
        var k=p[0]+':'+p[1];
        if(seenK[k]) return;
        seenK[k]=1; urls.push(p[1]);
      });
      if(!urls.length) return;
      var names=splitZh(zhOf(c));
      var derivs=uniq(checkedNames(c).concat(splitList(inputVal(c,'.manual-deriv'))));
      maxId+=1;
      var entry={ id:'b'+String(maxId).padStart(3,'0'), title_ko:cd.title_ko||'', title_zh:names[0]||'',
        platforms:uniq(urls.map(function(u){ return platOf(u)[0]; })), status:cd.completed?'完结':'连载', derivatives:derivs,
        url:urls[0], verified:'已核实', updated_at:today,
        urls:urls, disputed:false, feedbacks:[] };
      // 封面直链（screen.py 从榜单 / 详情接口带出来的）；没有就不写字段，网站上不显示
      if(cd.cover) entry.cover_url=cd.cover;
      if(names.length>1){ var e2={}; Object.keys(entry).forEach(function(k){ e2[k]=entry[k]; if(k==='title_zh') e2.title_zh_aliases=names.slice(1); }); entry=e2; }
      if(!entry.title_zh) noZh.push(entry.title_ko||c.dataset.id);
      if(urls.length>1) nMulti++;
      if(derivs.length) nDeriv++;
      added.push(entry);
      if(r) libRidi[r]=1; if(nt) libTitle[nt]=1;
    });
    if(noZh.length && !confirm('有 '+noZh.length+' 本要保留的书没填中文译名，导出后网站上只显示韩文书名：\n'+noZh.join('、')+'\n\n仍要导出？（点「取消」回去补填）')) return;
    var out=LIB.concat(added);
    // reviewed.json：累计的审核决定（旧记录保留，本页的卡按当前标记覆盖；点过「删除」的才进回收站，没标的记 pending）
    var decState={}; Object.keys(DEC).forEach(function(k){ decState[k]=DEC[k]; });
    mainCards.forEach(function(c){ var id=c.dataset.id, v=st[id]; decState[id]=(v==='keep')?'keep':(v==='del'?'del':'pending'); });
    allCards.forEach(function(c){ if(c.dataset.v==='archive' && st[c.dataset.id]==='keep'){ decState[c.dataset.id]='keep'; } });
    out.forEach(function(b){ var r=ridiId(b.url); if(r && decState[r]) decState[r]='keep'; });
    dl('books.json', JSON.stringify(out, null, 2)+'\n');
    dl('books.js', booksJs(out.map(publicOf)));
    dl('reviewed.json', JSON.stringify({updated_at:today, state:decState}, null, 2)+'\n');
    var nDel=mainCards.filter(function(c){ return st[c.dataset.id]==='del'; }).length;
    var msg='已导出 books.json、books.js、reviewed.json：新增 '+added.length+' 本，书库 '+LIB.length+' → '+out.length+' 本（本页标了删除 '+nDel+' 本）。'
      +'\n其中：有中文译名 '+(added.length-noZh.length)+' 本、带其它平台链接 '+nMulti+' 本、有衍生 '+nDeriv+' 本。'
      +(skipped.length?'\n已在书库里、没有重复添加 '+skipped.length+' 本：'+skipped.join('、'):'')
      +'\n把三个文件一起传到 GitHub 仓库根目录覆盖（reviewed.json 是回收站依据：只有你点过「删除」的才进回收站，没点保留也没点删除的只记 pending、不堆回收站）。'
      +'\n注意：导出基于生成这张审核页时的书库快照（'+LIB.length+' 本）。如果之后飞书同步或状态更新又提交过新版本，上传前请重新跑一轮，以免覆盖掉新改动。'
      +'\n如果浏览器只弹了一个文件，请允许本页「多文件下载」后再点一次。';
    alert(msg);
  }
  document.getElementById('export').addEventListener('click', exportLib);
  document.getElementById('bulkkeep').addEventListener('click', function(){
    var n=0;
    mainCards.forEach(function(c){ var v=c.dataset.v; if((v==='收'||v==='优先收') && !st[c.dataset.id]){ st[c.dataset.id]='keep'; n++; } });
    save(); render(); alert('已把「收/优先收」且未标记的 '+n+' 本标为保留（可再逐本改）。');
  });
  // ---- AI 评论分析（半自动）：复制评论包给免费网页模型 / 解析回复只显示建议，不改判定 ----
  var PACKS={}; try{ PACKS=JSON.parse(document.getElementById('pack-json').textContent||'{}')||{}; }catch(e){ PACKS={}; }
  var AI_KEY='screen-review-ai-v1';
  var ai={}; try{ ai=JSON.parse(localStorage.getItem(AI_KEY)||'{}')||{}; }catch(e){ ai={}; }
  function saveAi(){ try{ localStorage.setItem(AI_KEY, JSON.stringify(ai)); }catch(e){} }
  function escHtml(s){ return String(s==null?'':s).replace(/[&<>"']/g, function(ch){ return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[ch]; }); }
  var AI_PROMPT=[
    '【任务】你在帮我审核韩国网络小说候选。下面给了规则粗筛的判定和读者评论原文（Ridi 为主，部分书带 KakaoPage / Naver Series 评论，标签会注明）。',
    '请只根据评论原文（和简介）判断这本书有没有下面这些雷点，只输出一个 JSON 数组，不要输出任何解释文字或 Markdown 代码块。',
    '',
    '雷点口径：',
    '- 我们只要「无CP」（无恋爱线、无官配）的男频文：出现 BG 恋爱/官配/婚姻/后宫/女主倒贴/女配倒贴 → 雷；男配之间暧昧、兄弟情、好磕是加分项，不是雷。',
    '- 评论里只说「노잼 / 하차 / 별로 / 드랍 / 돈아깝다」而没有说明原因的，是无信息吐槽，不要当成雷点依据；把这类评论的序号填进 noise 数组。',
    '- 评论可能在骂作者、连载节奏、翻译、价格或拿别的书对比，不是在讲这本书的剧情，要区分；引用时只引用真正讲这本书的人设/关系的原句。',
    '- evidence 必须逐字照抄评论原文里的韩文句子（可只截取相关半句），不能改写、不能编造；没有就填空数组 []。',
    '- 拿不准就 suggest 填「待定」。',
    '',
    '输出格式（每本一个对象，全部放在一个 JSON 数组里）：',
    '[{"id":"书号","suggest":"收|待定|剔除","cp":"无CP|BG恋爱|后宫|女配倒贴|男配兄弟情|不明","evidence":["照抄原句"],"noise":[评论序号],"reason":"一句话原因"}]'
  ].join('\n');
  function bookSection(pk){
    var L=[];
    L.push('=== 书 id='+pk.id+' | 书名：'+pk.title+' | 分类：'+(pk.category||'')+' | 作者：'+(pk.authors||[]).join('/')+' ===');
    L.push('规则判定：'+(pk.verdict||'')+(pk.code?'（'+pk.code+'）':'')+(pk.reason?' —— '+pk.reason:''));
    if(pk.desc) L.push('简介：'+String(pk.desc).replace(/\s+/g,' ').slice(0,600));
    L.push('评论（序号 星级 赞数 标签 原文）：');
    (pk.reviews||[]).forEach(function(r,i){
      var star=(r[0]==null?'无分':r[0]+'★');
      L.push('['+(i+1)+'] '+star+' 赞'+r[1]+' '+(r[3]==='low'?'低分':(r[3]==='like'?'高赞':((r[3]&&r[3]!=='recent')?r[3]:'最新')))+' '+r[2]);
    });
    return L.join('\n');
  }
  function packText(pk){ return AI_PROMPT+'\n\n'+bookSection(pk); }
  function batchText(list){ return AI_PROMPT+'\n\n下面共 '+list.length+' 本书，请按 id 逐本判断，把全部结果放在同一个 JSON 数组里返回。\n\n'+list.map(bookSection).join('\n\n'); }
  function fallbackCopy(txt){ var t=document.createElement('textarea'); t.value=txt; t.style.position='fixed'; t.style.left='-9999px'; document.body.appendChild(t); t.select(); try{ document.execCommand('copy'); }catch(e){} t.remove(); }
  function copyText(txt, btn){
    function ok(){ if(btn){ var old=btn.dataset.lbl||btn.textContent; btn.dataset.lbl=old; btn.textContent='已复制 ✓'; if(btn.classList&&btn.classList.add) btn.classList.add('copied'); setTimeout(function(){ btn.textContent=old; if(btn.classList&&btn.classList.remove) btn.classList.remove('copied'); },1500); } }
    if(navigator.clipboard&&navigator.clipboard.writeText){ navigator.clipboard.writeText(txt).then(ok, function(){ fallbackCopy(txt); ok(); }); }
    else { fallbackCopy(txt); ok(); }
  }
  var packIds=mainCards.map(function(c){return c.dataset.id;}).filter(function(id){ return !!PACKS[id]; });
  // 悬浮窗贴着底部工具栏：工具栏高度不固定（电脑一行；手机两列，名单有内容时还多一行），量出来写进 --barh，CSS 里用它算悬浮窗的底边
  (function(){
    try{
      var bar=document.querySelector?document.querySelector('.bar'):null; if(!bar||!document.documentElement) return;
      function fit(){ var h=bar.offsetHeight; if(h) document.documentElement.style.setProperty('--barh', h+'px'); }
      if(window.ResizeObserver){ try{ new ResizeObserver(fit).observe(bar); }catch(e){} }
      window.addEventListener('resize', fit); window.addEventListener('load', fit); fit();
    }catch(e){}
  })();
  var BS_KEY='screen-review-aibs-v1';
  var aiBatchSize=10; try{ aiBatchSize=parseInt(localStorage.getItem(BS_KEY)||'10',10)||10; }catch(e){}
  if(aiBatchSize<1) aiBatchSize=10; if(aiBatchSize>100) aiBatchSize=100;
  var batches=[];
  function buildBatches(){ batches=[]; for(var i=0;i<packIds.length;i+=aiBatchSize){ batches.push(packIds.slice(i, i+aiBatchSize)); } }
  // 哪些批已经点过「复制本批」：记在 localStorage 里，关掉页面再打开 ✓ 还在（同一批 = 第一本的书号 + 本数；改了「每批」就是另一批，会重新算）
  var SENT_KEY='screen-review-aisent-v1', SENT_TTL=30*86400000;
  var sentBatches={};
  try{ var sb=JSON.parse(localStorage.getItem(SENT_KEY)||'{}'); if(sb&&typeof sb==='object'&&!Array.isArray(sb)) sentBatches=sb; }catch(e){}
  function saveSent(){ var now=Date.now(); for(var k in sentBatches){ if(!(sentBatches[k]>now-SENT_TTL)) delete sentBatches[k]; } try{ localStorage.setItem(SENT_KEY, JSON.stringify(sentBatches)); }catch(e){} }
  function batchKey(ids){ return ids&&ids.length?String(ids[0])+'-'+ids.length:''; }
  function isSent(ids){ var k=batchKey(ids); return !!(k&&sentBatches[k]>Date.now()-SENT_TTL); }
  function sentCount(){ return batches.filter(isSent).length; }
  function allBatchesText(){
    return batches.map(function(ids, idx){
      return '########## 第 '+(idx+1)+'/'+batches.length+' 批（'+ids.length+' 本：'+ids.map(function(id){ return PACKS[id].title; }).join('、')+'） ##########\n\n'
        + batchText(ids.map(function(id){ return PACKS[id]; }));
    }).join('\n\n\n');
  }
  function batchHead(ids, idx, txt){
    // 一批超过 4 万字符（约 12 本书）时提醒：输入太长，免费模型的回复容易写到一半被截断
    return '第 '+(idx+1)+'/'+batches.length+' 批 · '+ids.length+' 本 · '+txt.length+' 字符'
      +(txt.length>40000?'（太长，模型容易写到一半断掉，建议把每批改小）':'');
  }
  function renderBatches(){
    var box=document.getElementById('aibatches'); if(!box) return;
    buildBatches();
    var html='', nSent=0;
    batches.forEach(function(ids, idx){
      var txt=batchText(ids.map(function(id){ return PACKS[id]; })), sent=isSent(ids); if(sent) nSent++;
      var head=batchHead(ids, idx, txt);
      html+='<div class="aibatch"><div class="cap"><span'+(sent?' class="done"':'')+'>'+(sent?'✓ ':'')+escHtml(head)+'</span>'
        +'<button type="button" class="btn mini ai-bcopy" data-bi="'+idx+'">'+(sent?'再复制一次':'复制本批')+'</button></div>'
        +'<div class="cl">'+escHtml(ids.map(function(id){ return PACKS[id].title; }).join('、'))+'</div>'
        +'<textarea class="aipack" readonly>'+escHtml(txt)+'</textarea></div>';
    });
    box.innerHTML=html||'<div class="sub">本页没有可分析的候选。</div>';
    [].slice.call(box.querySelectorAll('.ai-bcopy')).forEach(function(btn){
      btn.addEventListener('click', function(){
        var ids=batches[parseInt(btn.dataset.bi,10)]||[]; if(!ids.length) return;
        var k=batchKey(ids); sentBatches[k]=Date.now(); saveSent();
        copyText(batchText(ids.map(function(id){ return PACKS[id]; })), btn);
        // 不整个重画（重画会把正文框的高度 / 滚动位置重置），只把这一批的标题、按钮和上面的计数改过来
        var span=btn.previousElementSibling;
        if(span&&!span.classList.contains('done')){ span.classList.add('done'); span.textContent='✓ '+span.textContent; }
        setTimeout(function(){ btn.textContent='再复制一次'; },1600);
        var info=document.getElementById('ai-binfo'); if(info){ info.textContent=info.dataset.base+(sentCount()?(' · 已复制 '+sentCount()+' 批'):''); }
      });
    });
    var info=document.getElementById('ai-binfo');
    if(info){ info.dataset.base=packIds.length?('共 '+packIds.length+' 本 → '+batches.length+' 批'):''; info.textContent=info.dataset.base+(nSent?(' · 已复制 '+nSent+' 批'):''); }
  }
  if(document.getElementById('aibatches')){
    var bsInp=document.getElementById('ai-bsize');
    if(bsInp){ bsInp.value=aiBatchSize; bsInp.addEventListener('change', function(){
      var n=parseInt(bsInp.value,10); if(!(n>=1)) n=10; if(n>100) n=100;
      aiBatchSize=n; bsInp.value=n; try{ localStorage.setItem(BS_KEY, String(n)); }catch(e){}
      renderBatches();
    }); }
    renderBatches();
    var dlAll=document.getElementById('ai-dlall');
    if(dlAll){ dlAll.addEventListener('click', function(){
      if(!packIds.length){ alert('本页没有可分析的候选'); return; }
      dl('评论分析包_'+packIds.length+'本_'+batches.length+'批.txt', allBatchesText(), 'text/plain;charset=utf-8');
    }); }
  }
  [].slice.call(document.querySelectorAll('.ai-copy')).forEach(function(btn){
    btn.addEventListener('click', function(){
      var pk=PACKS[btn.dataset.id];
      if(!pk){ alert('这本没有评论包（候选缺数据）'); return; }
      copyText(packText(pk), btn);
    });
  });
  (function(){
    var parseBtn=document.getElementById('ai-parse'); if(!parseBtn) return;
    var ta=document.getElementById('ai-in'), stat=document.getElementById('aistat');
    function tryJson(s){
      try{ return JSON.parse(s); }catch(e){
        try{ return JSON.parse(s.replace(/,\s*([\]}])/g,'$1')); }catch(e2){ return undefined; }  // 容忍模型多写的尾逗号
      }
    }
    // 回复被模型截断（最后那本只写了一半）时，把前面写完整的每一本捞出来，别让整批作废：
    // 逐字扫描，只收最外层配对完整的 {…}，字符串里的括号不算
    function completeObjects(txt){
      var out=[], depth=0, start=-1, inStr=false, esc=false, ch, o;
      for(var i=0;i<txt.length;i++){
        ch=txt.charAt(i);
        if(inStr){ if(esc) esc=false; else if(ch==='\\') esc=true; else if(ch==='"') inStr=false; continue; }
        if(ch==='"') inStr=true;
        else if(ch==='{'){ if(depth===0) start=i; depth++; }
        else if(ch==='}'&&depth>0){ depth--; if(depth===0&&start>=0){ o=tryJson(txt.slice(start,i+1)); if(o&&typeof o==='object'&&!Array.isArray(o)) out.push(o); start=-1; } }
      }
      return out;
    }
    function pickJson(txt){
      txt=String(txt||'').replace(/```(?:json)?/gi,'').trim();
      var j=tryJson(txt); if(Array.isArray(j)) return j; if(j&&typeof j==='object'){ if(Array.isArray(j.items)) return j.items; return [j]; }
      var a=txt.indexOf('['), b=txt.lastIndexOf(']');
      if(a>=0&&b>a){ var j2=tryJson(txt.slice(a,b+1)); if(Array.isArray(j2)) return j2; }
      var a2=txt.indexOf('{'), b2=txt.lastIndexOf('}');
      if(a2>=0&&b2>a2){ var o=tryJson(txt.slice(a2,b2+1)); if(o&&typeof o==='object'&&!Array.isArray(o)) return [o]; }
      var objs=completeObjects(txt); return objs.length?objs:null;
    }
    parseBtn.addEventListener('click', function(){
      var raw=String(ta.value||'').trim();
      if(!raw){ stat.textContent='先粘贴模型回复'; return; }
      var arr=pickJson(raw);
      if(!arr){ stat.textContent='没解析出 JSON——让模型只输出 JSON 数组再试，或检查回复是不是被截断了'; return; }
      // 某个 "id" 后面再没有 } → 这一本没写完（回复在末尾被截断）
      var cut=/"id"\s*:\s*"[^"]*"[^}]*$/.test(raw);
      var okN=0, unknown=[];
      arr.forEach(function(o){
        if(!o||typeof o!=='object') return;
        var id=String(o.id==null?'':o.id).trim();
        if(!id||!PACKS[id]){ if(id) unknown.push(id); return; }
        var ev=Array.isArray(o.evidence)?o.evidence:(o.evidence?[o.evidence]:[]);
        var noise=Array.isArray(o.noise)?o.noise:[];
        ai[id]={ suggest:String(o.suggest||'').trim(), cp:String(o.cp||'').trim(), reason:String(o.reason||'').trim(),
                 evidence:ev.slice(0,4).map(function(x){ return String(x).slice(0,160); }),
                 noise:noise.slice(0,12), ts:Date.now() };
        okN++;
      });
      saveAi(); render();
      stat.textContent='解析成功 '+okN+' 条'+(unknown.length?'；未匹配到本页书号：'+unknown.join('、'):'')
        +(cut?'；回复末尾被截断，最后那本没写完、没算进来——把「每批」改小（5 本左右）再发一次':'')
        +(okN?'；已显示在对应卡片上（只是建议，判定没变）':'');
    });
    var clearIn=document.getElementById('ai-clearin');
    if(clearIn){ clearIn.addEventListener('click', function(){ ta.value=''; stat.textContent='输入框已清空'; }); }
    document.getElementById('ai-clear').addEventListener('click', function(){
      if(confirm('清空所有卡片上的 AI 建议，并清掉各批的「✓ 已复制」标记？（不会清空上面的输入框）')){
        ai={}; saveAi(); sentBatches={}; saveSent(); render(); renderBatches(); stat.textContent='已清空卡片上的 AI 建议';
      }
    });
  })();
  render();
})();
</script>"""


# ============================ 归档 / 回收站 / 连载复评抽检 ============================

WATCH_NEG_RE = re.compile(
    r"여주|여주인공|히로인|로맨스|연애|하렘|후궁|결혼|하차|드랍|환불|망작|망했|노잼|재미없|"
    r"급발진|용두사미|날림|개연성|설정\s*구멍|씹덕|발연기|문체|작가\s*태도|휴재|"
    r"女主|感情线|恋爱|弃了|退款|烂尾|断更|停更", re.I)


def summary_stats(summary):
    """Ridi 评论接口的 summary → {n, avg, low}；low = 1~2 星占比(%)。"""
    s = summary or {}
    try:
        cnt = int(s.get("buyerRatingCount") or s.get("totalRatingCount") or 0)
    except Exception:
        cnt = 0
    avg = s.get("buyerRatingScore") if s.get("buyerRatingScore") is not None else s.get("totalRatingScore")
    try:
        avg = round(float(avg), 2) if avg is not None else None
    except Exception:
        avg = None
    vals = dist_list(s)
    low = low_share(vals) if vals else None
    if cnt == 0 and low is None:
        return None
    return {"n": cnt, "avg": avg, "low": low}


def archive_candidates(state, cands, items):
    """把本轮展示过的候选记进档案（回收站数据源）。只记抓取那一刻的快照，状态不自动同步。"""
    today = datetime.now(KST).strftime("%Y-%m-%d")
    arch = state.setdefault("archive", {})
    for c, s in zip(cands, items):
        rid = str(c.get("ridi_id") or "")
        if not rid:
            continue
        q = next((x for x in (c.get("ratings") or []) if isinstance(x, dict) and (x.get("platform") or "ridi") == "ridi"), None) or {}
        arch["ridi:" + rid] = {
            "id": rid,
            "title_ko": c.get("title_ko", ""),
            "authors": c.get("authors") or [],
            "url": c.get("url", ""),
            "completed": bool(c.get("completed")),
            "episodes": c.get("episodes"),
            "publish_date": c.get("publish_date", ""),
            "date": today,
            "verdict": s.get("verdict", ""),
            "rating": ({"avg": q.get("avg"), "count": q.get("count")} if q.get("count") else None),
            # 记住这一轮查到的东西：其它平台的同名作品、预填的中文译名、作者历史里被标记的作品（回收站里再看到它时不用重查）
            "hits": c.get("platform_hits") or [],
            "zh": c.get("title_zh_hint") or "",
            "author": compact_author(c.get("author_history")),
        }
    return len(arch)


def load_decisions(path):
    """读审核决定记录 reviewed.json（导出书库时一并下载、随 books.json/books.js 一起上传到仓库根目录）。
       结构 {updated_at, state: {ridi书号: "del"|"keep"|"pending"}}；文件不存在返回 {}。"""
    p = Path(path) if path else None
    if not p or not p.exists():
        return {}
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        st = j.get("state") if isinstance(j, dict) else None
        return {str(k): str(v) for k, v in (st or {}).items()} if isinstance(st, dict) else {}
    except Exception as e:
        print(f"[warn] reviewed.json 读不出来，当作没有: {e}")
        return {}


def archive_lists(state, lib, current_ids, decisions=None):
    """档案里抓过、不在书库、本轮也没出现的书 → (回收站, 搁置区)。
       回收站：reviewed.json 里 state == 'del'（你点过删除）的；搁置区：其余没点保留也没点删除的（pending / 没记录）。
       搁置不算删除、不进回收站；想看 / 想收随时点「保留」加回书库，或用 recheck 重抓（带最新评论）。"""
    lib_ids, lib_titles, lib_bases = books_index(lib)
    cur = set(str(x) for x in (current_ids or []))
    dec = decisions or {}
    recycle, pending = [], []
    for key, e in (state.get("archive") or {}).items():
        rid = str((e or {}).get("id") or key.split(":")[-1])
        if not rid or rid in lib_ids or rid in cur:
            continue
        t = (e or {}).get("title_ko") or ""
        if norm_title(t) in lib_titles or base_title(t) in lib_bases:
            continue
        d = dec.get(rid)
        if d == "del":
            recycle.append(e)
        elif d != "keep":
            pending.append(e)

    def order(e):
        return ((e or {}).get("date") or "", str((e or {}).get("id") or ""))
    recycle.sort(key=order, reverse=True)
    pending.sort(key=order, reverse=True)
    return recycle, pending


def watch_scan(a, state, lib, batch=10, sleep_s=0.3):
    """在库连载书的复评抽检（可选提醒，不影响书库）：
       每轮顺手抽 batch 本有 Ridi 链接的连载书，看 1~2 星占比 + 最新评论里的差评/雷点是否比上次抽检明显变多。
       轮转：没抽过的优先，其次上次抽检最早的。只做提醒，不自动下架。"""
    watch = state.setdefault("watch", {})
    targets = []
    for b in (lib or []):
        if b.get("status") != "连载":
            continue
        rid = None
        for u in ([b.get("url")] + list(b.get("urls") or [])):
            m = re.search(r"ridibooks\.com/(?:library/)?books/(\d+)", str(u or ""))
            if m:
                rid = m.group(1)
                break
        if rid:
            targets.append((rid, b))
    if not targets:
        return {"checked": 0, "total": 0, "alerts": [], "batch": batch}
    targets.sort(key=lambda x: ((watch.get(x[0]) or {}).get("checked_at") or ""))
    take = targets[:max(0, batch)]
    today = datetime.now(KST).strftime("%Y-%m-%d")
    alerts, checked = [], 0
    for rid, b in take:
        try:
            reviews, summary = fetch_reviews(rid, pages=0, recent_pages=1, like_pages=0)
        except Exception as ex:
            print(f"  ! 抽检 {rid} 失败: {ex}")
            continue
        st = summary_stats(summary)
        if not st:
            continue
        negs = []
        for r in reviews:
            txt = (r.get("text") or "").strip()
            if not txt:
                continue
            rating = r.get("rating")
            lowstar = rating is not None and float(rating) <= 2
            negword = bool(WATCH_NEG_RE.search(txt))
            if lowstar or (negword and (rating is None or float(rating) <= 3)):
                negs.append(txt[:90])
        prev = watch.get(rid) or {}
        cur = {"title": b.get("title_ko") or "", "url": f"https://ridibooks.com/books/{rid}",
               "low": st["low"], "n": st["n"], "avg": st["avg"], "neg": len(negs),
               "checked_at": today}
        if prev.get("low") is not None and st["low"] is not None:
            d_low = round(st["low"] - float(prev.get("low") or 0), 1)
            d_neg = len(negs) - int(prev.get("neg") or 0)
            if d_low >= 3.0 or d_neg >= 3:
                alerts.append({"id": rid, "title": cur["title"], "url": cur["url"],
                               "low_before": prev.get("low"), "low_now": st["low"],
                               "neg_before": prev.get("neg"), "neg_now": len(negs),
                               "avg_before": prev.get("avg"), "avg_now": st["avg"],
                               "n": st["n"], "since": prev.get("checked_at"), "samples": negs[:3]})
        watch[rid] = cur
        checked += 1
        time.sleep(sleep_s)
    print(f"[watch] 在库连载书抽检 {checked}/{len(targets)} 本，复评提醒 {len(alerts)} 本")
    for al in alerts:
        print(f"  · 复评提醒: {al['title']} 低分占比 {al['low_before']}%→{al['low_now']}%，近期差评 {al['neg_before']}→{al['neg_now']}")
    return {"checked": checked, "total": len(targets), "alerts": alerts, "batch": batch,
            "date": today}


def watch_html(w):
    if not w or not w.get("total"):
        return ""
    alerts = w.get("alerts") or []
    if alerts:
        items = []
        for al in alerts:
            samples = "".join(f'<div>· {esc(x)}</div>' for x in (al.get("samples") or []))
            items.append(f"""<div class="witem">
  <div><a class="go" href="{esc(al['url'])}" target="_blank" rel="noopener noreferrer">{esc(al['title'])} ↗</a> <span class="id">#{esc(al['id'])}</span></div>
  <div class="sub">1~2 星占比 {esc(al['low_before'])}% → <b>{esc(al['low_now'])}%</b>；近期差评 {esc(al['neg_before'])} → <b>{esc(al['neg_now'])}</b> 条；均分 {esc(al['avg_before'])} → {esc(al['avg_now'])}（{esc(al['n'])} 人）；对比 {esc(al['since'])} 那次抽检</div>
  <div class="ev">{samples or '<div>（最近 20 条评论里没有可直接引用的句子）</div>'}</div>
</div>""")
        inner = "".join(items)
    else:
        inner = '<div class="sub">本轮抽检的在库连载书，低分占比和近期差评都没有明显变化。</div>'
    return f"""<details class="watchbox"{' open' if alerts else ''}>
  <summary>复评提醒 · 在库连载书轮转抽检：本轮 {w.get('checked', 0)}/{w.get('total', 0)} 本，异常 {len(alerts)} 本
    <span class="sub">（只提醒、不自动下架；不想看可以直接忽略）</span></summary>
  <div class="wbody">{inner}</div>
</details>"""


def zh_row_html():
    """中文译名输入行（预填的参考译名由页面脚本填进去）。"""
    return ('<div class="zhrow"><span class="k">中文译名</span>'
            '<input class="zin zhin" data-zh="1" autocomplete="off" '
            'placeholder="填中文书名；多个用 / 分隔（第一个为主译名，其余为又名）"><span class="note"></span></div>')


PLAT_SHORT = {"NaverSeries": "Naver", "KakaoPage": "KakaoPage", "RidiBooks": "Ridi"}


def hit_link(h):
    return (f'<a class="lk" href="{esc(h.get("url"))}" target="_blank" rel="noopener noreferrer" '
            f'title="在新标签页打开 {esc(PLAT_SHORT.get(h.get("platform"), h.get("platform")))} 上的这个作品页">↗</a>')


def form_rows(hits, deriv_options):
    """审核卡上的填写区：其它平台（自动匹配到的同名小说 + 手动补链接）和衍生（勾选 + 手填）。
       同名同作者的小说链接默认勾上；单行本 → 韩版电子书、漫画改编 → 漫画，书名作者都对得上的也默认勾上；其余留给人工判断。
       选项做成胶囊：和候选一样的内容（书名 / 作者）不再重复写，只标版本和有出入的地方。"""
    plats, derivs = [], []
    deriv_by_name = {}  # 同一种衍生只列一次；Naver / KakaoPage 都有时，优先展示作者对得上的那条
    for h in hits or []:
        kind = h.get("kind") or "novel"
        exact = bool(h.get("exact"))
        # 旧档案里没有这两个标记：有 exact 的当成两个都成立
        tmatch = bool(h.get("tmatch", exact))
        amatch = bool(h.get("amatch", exact))
        if kind == "novel":
            if exact:
                note = "同名同作者"
            elif tmatch:
                note = "书名相同，作者不同，请核对"
            elif amatch:
                note = "作者相同，书名略有出入，请核对"
            else:
                note = "书名相近，作者也不同，请核对"
            extra = "" if tmatch else f' <span class="sub">{esc(h.get("title"))}</span>'
            who = f'<span class="sub">（{esc(h.get("author"))}）</span>' if (h.get("author") and not amatch) else ""
            plats.append(f'<label class="fopt"><input type="checkbox" class="plat" data-url="{esc(h.get("url"))}"'
                         f'{" checked" if exact else ""}> <b>{esc(h.get("platform"))}</b>{extra}{who}'
                         f'<span class="sub">{note}</span> {hit_link(h)}</label>')
            continue
        name = DERIV_NAME.get(kind, "漫画")
        cur = deriv_by_name.get(name)
        if cur is not None and not (exact and not cur.get("exact")):
            continue
        deriv_by_name[name] = h
    for name, h in deriv_by_name.items():
        kind, exact = h.get("kind") or "novel", bool(h.get("exact"))
        plat = esc(PLAT_SHORT.get(h.get("platform"), h.get("platform")))
        who = f'（{esc(h.get("author"))}）' if (h.get("author") and not exact) else ""
        if kind == "webtoon":
            sub = f"{plat} 漫画版" + ("" if exact else f"{who} · 署名和原著作者对不上，请核对")
            on = exact
        elif kind == "book":
            sub = f"{plat} 单行本" + ("" if exact else f"{who} · 作者不同，请核对")
            on = exact
        else:
            sub, on = f"{who} · 书名相同，作者不同，请核对", False
        derivs.append(f'<label class="fopt"><input type="checkbox" class="deriv" data-name="{esc(name)}"'
                      f'{" checked" if on else ""}> <b>{esc(name)}</b><span class="sub">{sub}</span> {hit_link(h)}</label>')
    for name in deriv_options:
        if name not in deriv_by_name:
            derivs.append(f'<label class="fopt"><input type="checkbox" class="deriv" data-name="{esc(name)}"> <b>{esc(name)}</b></label>')
    return (
        '<div class="frow"><span class="k">其它平台</span><div class="fopts">' + "".join(plats) + '</div>'
        '<input class="zin manual-links" autocomplete="off" placeholder="手动补链接（可多个，空格分隔）"></div>'
        '<div class="frow"><span class="k">衍生</span><div class="fopts">' + "".join(derivs) + '</div>'
        '<input class="zin manual-deriv" autocomplete="off" placeholder="其它衍生（多个用 / 分隔）"></div>')


def author_history_html(ah, s=None):
    """审核卡上的「作者历史作品」区块：red=言情/R19（标红+已降待定），yellow=仅 19禁（标黄不降级）。"""
    if not isinstance(ah, dict):
        return ""
    lvl = ah.get("level")
    works = [w for w in (ah.get("works") or []) if isinstance(w, dict)]

    def wlink(w):
        cats = "/".join(w.get("cats") or []) or "分类未查"
        tags = cats + (" · 19+" if w.get("adult") else "")
        return (f'<a href="{esc(w.get("url"))}" target="_blank" rel="noopener noreferrer">{esc(w.get("title"))}</a>'
                f'<span class="tag">{esc(PLAT_SHORT.get(w.get("platform"), w.get("platform")))} · {esc(tags)}</span>')

    if lvl in ("red", "yellow"):
        key = "red" if lvl == "red" else "yellow"
        bad = [w for w in works if w.get("flag") == key]
        rest = [w for w in works if w.get("flag") != key]
        if key == "red":
            from_v = (s or {}).get("verdict_before_author") if isinstance(s, dict) else ""
            head = "⚠ 作者其他作品里有言情 / R19 作品" + (f" → 已从「{esc(from_v)}」降为待定" if from_v else "")
            note = '<div class="tag">自动搜索 + 分类字段判断，同名作者 / 跨平台笔名可能不准，自己点开链接确认。</div>'
        else:
            head = "提示：作者其他作品有 19禁 作品（非言情分类，仅提示、不降级）"
            note = ""
        rest_html = ""
        if rest:
            rest_html = (f'<details class="ahd"><summary>作者其他作品（不算命中）{len(rest)} 部</summary><div class="ahw">'
                         + "".join(f"<span>{wlink(w)}</span>" for w in rest[:10]) + "</div></details>")
        elif ah.get("others"):
            rest_html = f'<div class="tag">另有 {int(ah["others"])} 部作品未命中</div>'
        return (f'<div class="ah {key}"><b>{head}</b><div class="ahw">'
                + "".join(f"<span>{wlink(w)}</span>" for w in bad[:8]) + "</div>" + note + rest_html + "</div>")
    if works:
        return (f'<details class="ahd"><summary>作者其他作品 {len(works)} 部（自动搜：未见言情 / 19+）</summary>'
                '<div class="ahw">' + "".join(f"<span>{wlink(w)}</span>" for w in works[:12]) + "</div></details>")
    if ah.get("others"):
        return (f'<div class="sub" style="font-size:12.5px;margin:0 0 8px">作者其他作品 {int(ah["others"])} 部'
                '（自动搜：未见言情 / 19+）</div>')
    return ""


def build_pack_data(cands, items):
    """给审核页的「AI 评论分析包」准备数据：所有候选都有（含剔除的，方便复核）。"""
    packs = {}
    for c, s in zip(cands, items or []):
        cid = str(c.get("ridi_id") or c.get("id") or "")
        if not cid:
            continue
        if not isinstance(s, dict):
            s = {}
        revs = []
        for r in (c.get("reviews") or []):
            if not isinstance(r, dict):
                continue
            t = str(r.get("text") or r.get("content") or "").strip()
            if not t:
                continue
            try:
                rt = int(r.get("rating")) if r.get("rating") is not None else None
            except Exception:
                rt = None
            revs.append([rt, int(r.get("likes") or 0), t[:300],
                         {"rating_asc": "low", "like": "like"}.get(r.get("sort") or "", "recent")])
        # 跨平台评论也塞进评论包（标签直接写「Kakao·最多赞」这类文字，AI 只当补充证据）
        pr = c.get("platform_reviews") or {}
        if isinstance(pr, dict):
            for pk, plab, sorts in (("kakao", "Kakao", (("like", "最多赞"), ("latest", "最新"))),
                                    ("naver", "Naver", (("newest", "最新"),))):
                d = pr.get(pk) or {}
                for sk, stag in sorts:
                    for r in (d.get(sk) or []):
                        t = str(r.get("text") or "").strip()
                        if not t:
                            continue
                        revs.append([None, int(r.get("likes") or 0), t[:300], f"{plab}·{stag}"])
        packs[cid] = {
            "id": cid, "title": c.get("title_ko", ""), "category": c.get("category", ""),
            "authors": c.get("authors") or [], "desc": (c.get("description") or "")[:800],
            "verdict": s.get("verdict", ""), "code": s.get("code", ""),
            "reason": (s.get("reason") or "")[:240], "reviews": revs,
        }
    return packs


def recycle_card_html(i, e, deriv_options=()):
    rid = str(e.get("id") or "")
    rows = form_rows(e.get("hits"), deriv_options)
    meta = []
    if e.get("authors"):
        meta.append(esc("、".join(e["authors"])))
    if e.get("episodes"):
        meta.append(f'{esc(e["episodes"])} 话')
    meta.append(f'抓取时：{"完结" if e.get("completed") else "连载"} · {esc(e.get("date") or "")}')
    rating = e.get("rating") or {}
    stats = (f'<div class="stats">抓取时 Ridi 评分 <b>{esc(rating.get("avg"))}</b> / 5（{esc(rating.get("count"))} 人）</div>'
             if rating.get("count") else "")
    badge = (f'<span class="badge v-wait">当时判定：{esc(e.get("verdict"))}</span>' if e.get("verdict") else "")
    return f"""
<article class="card arc" data-id="{esc(rid)}" data-v="archive">
  <div class="head">
    <div class="num">{i}</div>
    <div>
      <div class="tko">{esc(e.get('title_ko'))}<span class="id">#{esc(rid)}</span>{badge}</div>
      <div class="sub">{' · '.join(meta)}</div>
    </div>
    <div class="hs">{stats}
      <div class="acts"><a class="go" href="{esc(e.get('url'))}" target="_blank" rel="noopener noreferrer">Ridi 直达 ↗</a>
        <div class="decide"><button class="btn keep" data-v="keep">保留（加回书库）</button></div></div>
    </div>
  </div>
  {author_history_html(e.get("author"))}
  <div class="form">{zh_row_html()}{rows}</div>
</article>"""


def platform_reviews_html(c):
    """跨平台评论（KakaoPage / Naver Series）：和 Ridi 评论证据分开展示（规则引擎只用 Ridi 评论，不改判定）。"""
    pr = c.get("platform_reviews") or {}
    if not isinstance(pr, dict) or not pr:
        return ""
    head, blocks, total = [], [], 0
    specs = (("kakao", "KakaoPage", (("like", "最多赞"), ("latest", "最新"))),
             ("naver", "Naver Series", (("newest", "最新"),)))
    for key, label, sorts in specs:
        d = pr.get(key) or {}
        if not d:
            continue
        n = sum(len(d.get(s) or []) for s, _ in sorts)
        if not n:
            continue
        total += n
        head.append(f"{label} {n} 条（全站 {int(d.get('total') or 0)} 条）")
        rows = []
        for s, tag in sorts:
            its = list(d.get(s) or [])
            if key == "naver":  # Naver 只有最新序（无按赞排序）：展示时挑赞高的前 5 条
                its = sorted(its, key=lambda x: -int(x.get("likes") or 0))[:5]
            for r in its[:5]:
                extra = f' · 回复{int(r.get("replies") or 0)}' if r.get("replies") else ""
                dis = f' 踩{int(r.get("dislikes") or 0)}' if r.get("dislikes") else ""
                ttl = f'·{esc(str(r.get("title") or "")[:24])} ' if r.get("title") else ""
                rows.append(f'<div><span class="k">{label}·{tag}</span> 赞{int(r.get("likes") or 0)}{dis}{extra} · '
                            f'{ttl}{esc(str(r.get("text") or "")[:130])}</div>')
                if r.get("reply_texts"):
                    rows.append(f'<div><span class="k">{label}·回复</span> '
                                f'{esc(" / ".join(r["reply_texts"][:2])[:160])}</div>')
        blocks.append("".join(rows))
    if not total:
        return ""
    return (f'<details class="evd"><summary>其他平台评论（来源：KakaoPage / Naver Series）{"；".join(head)}'
            f'（点开看抽样原文；只作参考，不参与规则判定）</summary><div class="ev">{"".join(blocks)}</div></details>')


def card_html(i, c, s, deriv_options=()):
    v = s.get("verdict", "")
    q = s.get("quality") or {}
    sig = q.get("signals") or {}
    _rts = [x for x in (c.get("ratings") or []) if isinstance(x, dict)]
    rating = next((x for x in _rts if (x.get("platform") or "ridi") == "ridi"), None) or (_rts[0] if _rts else {})
    rows = form_rows(c.get("platform_hits"), deriv_options)
    evidence = flat_evidence(s)
    hits = []
    for tag, key in (("文笔差评", "writingHits"), ("套路差评", "clicheHits"), ("更新问题", "updateHits")):
        for line in (q.get(key) or [])[:3]:
            hits.append(f'<div><span class="k">{tag}</span> {esc(line)}</div>')

    meta_bits = []
    if c.get("authors"):
        meta_bits.append(esc("、".join(c["authors"])))
    meta_bits.append(esc(c.get("category") or ""))
    if c.get("publish_date"):
        meta_bits.append("出版 " + esc(c["publish_date"]))
    if c.get("episodes"):
        meta_bits.append(f'{esc(c["episodes"])} 话' + ("（完结）" if c.get("completed") else "（连载）"))
    if c.get("rank"):
        meta_bits.append(f'榜单第 {c["rank"]} 名')

    if rating.get("count"):
        share = low_share(rating.get("dist") or [])
        low = f'，1~2 星占比 {share}%' if share is not None else ""
        main_stats = (f'Ridi 评分 <b>{rating["avg"]:.2f}</b> / 5（{rating["count"]} 人{low}）'
                      + (f'；贝叶斯修正后 <b>{sig["shrunk"]}</b>' if sig.get("shrunk") is not None else ""))
    else:
        main_stats = 'Ridi 暂无评分'
    plat_bits = []
    for rt in _rts:
        if rt is rating or (rt.get("platform") or "") not in ("kakao", "naver") or rt.get("avg") is None:
            continue
        nm = {"kakao": "KakaoPage", "naver": "Naver Series"}.get(rt.get("platform"), rt.get("platform"))
        cnt = f"（{esc(rt.get('count'))} 人）" if rt.get("count") else ""
        plat_bits.append(f'<span class="xp">{esc(nm)} <b>{esc(rt["avg"])}</b>/{esc(rt.get("scale", 5))}<i>{cnt}</i></span>')
    # 跨平台评分单独一行放在书名下面；塞进右栏的话文字太长，会把书名挤成一个字宽
    plat_html = ('<div class="xplat"><span class="k">跨平台评分（折算计入口碑）</span>' + "".join(plat_bits) + "</div>") if plat_bits else ""
    stats = f'<div class="stats">{main_stats}</div>'

    old_flag = ' <span class="badge v-wait">老书/修订版</span>' if sig.get("old_reissue") else ""
    if c.get("prev_verdict"):
        old_flag += f' <span class="badge v-wait">重审 · 上次判定 {esc(c["prev_verdict"])}</span>'
    if c.get("prev_pending"):
        old_flag += ' <span class="badge v-wait">上次搁置（没定）· 本次重新抓了评论</span>'
    alts = (c.get("alt_versions") or [])[:3]
    alt_html = ('<div class="alt-links">' + "".join(
        f'<a class="go alt" href="{esc(x.get("url"))}" target="_blank" rel="noopener noreferrer">'
        f'{"套装" if x.get("is_set") else "另一版本"}：{esc(x.get("title"))} ↗</a>' for x in alts) + "</div>") if alts else ""
    # 评论证据默认折叠：判定理由一行就够看，想细看再展开。
    # 不管有没有命中雷点都显示评论概况（来源 Ridi + 抓了几条）；没命中时给几条抽样原文，证明评论抓到了、也方便自己扫一眼
    rv = [r for r in (c.get("reviews") or []) if isinstance(r, dict) and str(r.get("text") or "").strip()]
    rv_low = sum(1 for r in rv if r.get("sort") == "rating_asc")
    rv_like = sum(1 for r in rv if r.get("sort") == "like")
    rv_new = len(rv) - rv_low - rv_like
    rv_counts = f"共抓取 {len(rv)} 条（低分 {rv_low} / 最新 {rv_new} / 高赞 {rv_like}）"
    ev_html = ""
    if evidence or hits:
        ev_html = (f'<details class="evd"><summary>评论证据（Ridi + KakaoPage / Naver 跨平台评论）{len(evidence) + len(hits)} 条 · {rv_counts}（点开看原文）</summary><div class="ev">'
                   + "".join(f'<div><span class="k">命中</span> {esc(x)}</div>' for x in evidence[:4]) + "".join(hits)
                   + "</div></details>")
    elif rv:
        sample = [r for r in rv if r.get("sort") == "like"][:2] + [r for r in rv if r.get("sort") == "rating_asc"][:3]
        if len(sample) < 4:
            sample += [r for r in rv if r.get("sort") not in ("like", "rating_asc")][:4 - len(sample)]
        srows = []
        for r in sample:
            star = f"{r.get('rating')}★" if r.get("rating") is not None else "无分"
            tag = {"rating_asc": "低分", "like": "高赞"}.get(r.get("sort"), "最新")
            srows.append(f'<div><span class="k">Ridi·{tag}</span> {esc(star)} 赞{int(r.get("likes") or 0)} · {esc(str(r.get("text") or "")[:130])}</div>')
        ev_html = (f'<details class="evd"><summary>评论（来源：Ridi）{rv_counts} · 规则未命中雷点/文笔差评（点开看抽样原文）</summary>'
                   f'<div class="ev">{"".join(srows)}</div></details>')
    else:
        ev_html = '<div class="sub" style="font-size:12.5px;margin:0 0 8px">评论：本次未抓到 Ridi 评论（接口失败或本书暂无评论）</div>'
    ev_html += platform_reviews_html(c)
    decide = ('<div class="decide"><button class="btn keep" data-v="keep">保留</button>'
              '<button class="btn del" data-v="del">删除</button></div>')
    ah_html = author_history_html(c.get("author_history"), s)
    cid = c.get("ridi_id")
    ai_btn = (f'<button type="button" class="btn ai-copy" data-id="{esc(cid)}" '
              f'title="复制这一本的评论+提示词，粘给免费网页模型做语义分析">复制评论包</button>')
    return f"""
<article class="card" data-id="{esc(cid)}" data-v="{esc(v)}">
  <div class="head">
    <div class="num">{i}</div>
    <div>
      <div class="tko">{esc(c.get('title_ko'))}<span class="id">#{esc(cid)}</span>
        <span class="badge {VERDICT_CLASS.get(v, 'v-wait')}">{esc(v)} · {esc(s.get('code'))}</span>{old_flag}
      </div>
      <div class="sub">{' · '.join(meta_bits)}</div>
    </div>
    <div class="hs">
      {stats}
      <div class="acts"><a class="go" href="{esc(c.get('url'))}" target="_blank" rel="noopener noreferrer">Ridi 直达 ↗</a>{ai_btn}</div>
    </div>
  </div>
  {alt_html}
  {plat_html}
  <div class="why"><b>为什么是这个判定：</b>{esc(s.get('reason'))}</div>
  {ah_html}
  {ev_html}
  <div class="ai-note" data-ai="{esc(cid)}" style="display:none"></div>
  <div class="form">{zh_row_html()}{rows}</div>
  <div class="foot">{decide}</div>
</article>"""


def build_review_html(src, screened, out_path, lib=None, recycle=None, watch_info=None, decisions=None, pending=None):
    cands = src.get("candidates", [])
    items = screened.get("items", [])
    rows = [(VERDICT_ORDER.get(s.get("verdict"), 9), c, s) for c, s in zip(cands, items)]
    rows.sort(key=lambda x: x[0])
    n = {k: sum(1 for _, _, s in rows if s.get("verdict") == k) for k in ("待定", "收", "优先收", "剔除")}
    lib = lib or []
    recycle = recycle or []
    pending = pending or []
    # 衍生勾选项以飞书表的字段选项为准（screen/vocab.json，Sync from Feishu 生成；飞书里加了选项、同步一次就跟着变），
    # 再补上书库里出现过、但飞书选项里没有的（按出现次数），免得旧条目用过的选项没地方勾
    freq = {}
    for b in lib:
        for d in b.get("derivatives") or []:
            if d:
                freq[d] = freq.get(d, 0) + 1
    vocab = load_vocab(Path(__file__).resolve().parent)
    deriv_options = [str(d).strip() for d in (vocab.get("derivatives") or []) if str(d).strip()]
    n_feishu = len(deriv_options)
    for d, _ in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0])):
        if d not in deriv_options:
            deriv_options.append(d)
    if n_feishu:
        print(f"[vocab] 衍生选项 {n_feishu} 个来自飞书字段（{vocab.get('updated_at') or '更新时间未知'} 同步）"
              + (f"，书库里另有 {len(deriv_options) - n_feishu} 个飞书没有的也一并列出" if len(deriv_options) > n_feishu else ""))
    else:
        print(f"[vocab] 没有飞书字段词表 screen/vocab.json（跑一次 Sync from Feishu 就会有），"
              f"衍生选项取自书库里出现过的 {len(deriv_options)} 个")
    body = "".join(card_html(i, c, s, deriv_options) for i, (_, c, s) in enumerate(rows, 1))
    recycle_html = ""
    if recycle:
        rc = "".join(recycle_card_html(i, e, deriv_options) for i, e in enumerate(recycle, 1))
        recycle_html = f"""<details class="recycle" id="recycle">
  <summary>回收站（你点过「删除」的书）· {len(recycle)} 本 <span class="sub">只收你明确点过删除、且不在书库的；没标的/待定的不算删除。快照不随状态更新；点「保留」可加回书库</span></summary>
  <div class="recycle-list">{rc}</div>
</details>"""
    else:
        recycle_html = ('<div class="recycle" id="recycle"><div class="sub" style="color:#8a97a6;font-size:13px">'
                        '回收站：暂无（只收你点过「删除」的书；导出时下载的 reviewed.json 上传后才会记进来。'
                        '没点保留也没点删除的书不算删除、不会堆到这里，而是放在上方「搁置区」）</div></div>')
    pending_html = ""
    if pending:
        pc = "".join(recycle_card_html(i, e, deriv_options) for i, e in enumerate(pending, 1))
        pending_html = f"""<details class="recycle pendingbox" id="pending">
  <summary>搁置区（没点保留也没点删除的）· {len(pending)} 本 <span class="sub">不算删除、不进回收站；想收回就点「保留」，要重看评论就用 recheck 重抓</span></summary>
  <div class="recycle-list">{pc}</div>
</details>"""
    # 导出用的候选精简数据（给审核页里的 JS 生成新书条目；回收站 / 搁置区里的书也在内）
    cand_payload = []
    for c in cands:
        d = {"id": c.get("ridi_id") or c.get("id"), "title_ko": c.get("title_ko", ""),
             "completed": bool(c.get("completed")), "url": c.get("url", "")}
        if c.get("cover"):
            d["cover"] = c["cover"]
        cand_payload.append(d)
    for e in list(recycle) + list(pending):
        rid, u = str(e.get("id") or ""), e.get("url") or ""
        cand_payload.append({"id": rid, "title_ko": e.get("title_ko", ""), "completed": bool(e.get("completed")), "url": u})
    def embed(obj):
        # 嵌进 <script type="application/json">：把 < 整个转义成 JSON 转义，
        # 既杜绝 </script> 截断，也杜绝 <!--<script 把后面的真脚本吞进数据块
        return json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")

    lib_json, cand_json = embed(lib), embed(cand_payload)
    # 预填的中文译名：本轮候选的 + 回收站里记过的（页面脚本拿它填进输入框；manual = zh_hints.json 人工译名，mt = 机器翻译）
    zh_map = {}
    for c in cands:
        if c.get("title_zh_hint"):
            zh_map[str(c.get("ridi_id") or c.get("id"))] = {"zh": c["title_zh_hint"], "src": c.get("hint_src") or ""}
    for e in list(recycle) + list(pending):
        rid = str(e.get("id") or "")
        if rid not in zh_map and e.get("zh"):
            zh_map[rid] = {"zh": e["zh"], "src": "manual"}
    zh_json = embed(zh_map)
    # 平台 → 链接域名（vocab.json 的 platform_hosts）：页面脚本靠它认「手动补链接」里填的是哪个平台
    vocab_json = embed({"platform_hosts": vocab.get("platform_hosts") or {}})
    # AI 评论分析包（待定/收/优先收 的评论原文；页面脚本拼成给免费网页模型的提示词）
    packs = build_pack_data(cands, items)
    pack_json = embed(packs)
    dec_json = embed(decisions or {})
    ai_box_html = ""
    if packs:
        # 悬浮窗（.aibox 固定在底部工具栏上方）：收起只剩一条标题；点开后从上到下是 用法 → 每批 → 各批评论包 → 粘贴框 → 解析
        ai_box_html = f'''<details class="aibox" id="aibox">
  <summary>AI 评论分析 <span class="sub">{len(packs)} 本评论包 · 复制 → 发给模型 → 粘回解析</span><span class="aix" title="收起来，只剩右下角一条">收起 ✕</span></summary>
  <div class="aibody">
    <details class="aihelp"><summary>用法说明</summary><div class="sub">半自动、可选：只显示建议，不改判定、不影响导出。① 下面「每批」填几本，就按几本一批分开，<b>每批旁边各有一个「复制本批」</b>——比如 30 本填 10 就是 3 批，分 3 次发；卡片上的「复制评论包」只发一本（含被规则剔除的评论也能发）。② 粘到任意免费网页模型（智谱 / 通义 / DeepSeek / Kimi 等）发送。③ 把模型回复整段粘到最下面的框里，点「解析并标记」，建议会显示在对应卡片上。复制过的批次会一直标着 ✓，关掉页面再打开也还在。<br>每批别贪多：免费模型一次能输出的字数有限，一批太多回复会被截断（开着「深度思考」的更容易断），5~10 本一批最稳。回复被截断时，页面会把写完整的几本先解析进来。</div></details>
    <div class="airow"><label class="sub">每批 <input id="ai-bsize" type="number" min="1" max="100" value="10" style="width:58px;padding:2px 6px;border:1px solid #c9c0ea;border-radius:5px"> 本</label><button type="button" class="btn mini" id="ai-dlall">下载全部分批 .txt</button><span class="sub" id="ai-binfo"></span></div>
    <div id="aibatches"></div>
    <textarea id="ai-in" class="aiin" placeholder="模型的回复整段粘到这里（多说几句也没关系）"></textarea>
    <div class="airow"><button type="button" class="btn mini" id="ai-parse">解析并标记</button><button type="button" class="btn mini" id="ai-clearin" title="只清空上面这个粘贴框的内容">清空输入框</button><button type="button" class="btn mini" id="ai-clear" title="清掉已经解析到卡片上的 AI 建议，并清掉各批的 ✓ 已复制标记（不会清空输入框）">清空卡片建议</button><span id="aistat"></span></div>
  </div>
</details>'''
    empty_tip = ('' if rows else
                 '<div class="tip"><b>本轮没有新候选：</b>榜单范围里的书都已收录或已抓过。'
                 '想继续找，换 period=DAILY / MONTHLY，或把 offset 往后翻再跑；'
                 '上一轮没审完 / 审核页过期了，把 recheck 填成 30 再跑一次，会把那些书重新列出来。'
                 '下面的复评提醒和回收站照常可用。</div>\n')
    # 页面顶部「这页怎么来的」：把 count / recheck 的作用写在页面上，免得只出 1 本时一头雾水
    si = src.get("source") or {}
    src_note = ""
    if si:
        nt = si.get("new_taken")
        nt = len(cands) if nt is None else nt
        rc = si.get("recheck") or 0
        rct = si.get("recheck_taken") or 0
        bits = [f"进页面的书 = <b>新候选 {nt} 本</b>（count={esc(si.get('count', ''))}，"
                f"来源 Ridi {esc(si.get('period', ''))} 榜 offset={esc(si.get('offset', 0))}）"]
        if rc:
            bits.append(f"＋ 重审最近 <b>{esc(rc)}</b> 本里实际取到 <b>{rct}</b> 本（recheck={esc(rc)}）")
        small_tip = ""
        if nt == 0:
            small_tip = ("<br><b>为什么只有这几本：</b>榜单这段里本轮没有新候选（都被「已收录 / 已抓过 / 连载未完结」跳过），"
                         "页面上的书全部来自你填的 recheck。想一次多审几本：把 Workflow 的 <b>recheck 填 30</b> 重跑；"
                         "想看榜单里的新书：<b>period 换 DAILY / MONTHLY</b>，或把 <b>offset</b> 往后填。")
        src_note = ('<div class="tip srcnote"><b>这页怎么来的：</b>' + " ".join(bits)
                    + "。<br>Workflow 里两个数字是分开的：<b>count</b> = 从榜单挑多少本<b>新</b>候选；"
                      "<b>recheck</b> = 把档案里最近 N 本<b>已抓过</b>的重新抓评论、重新出页。两个互不影响——"
                      "count 填 30、recheck 填 1、又碰上榜单没新书时，页面就只有 1 本。" + small_tip + "</div>")
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>候选审核页 · Ridi 奇幻榜</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<h1>候选审核页</h1>
<p class="lead">抓取时间 {esc(src.get('fetched_at'))} ｜ 规则版本 {esc(screened.get('rules_version'))} ｜ 共 {len(rows)} 本：待定 {n['待定']}、收/优先收 {n['收'] + n['优先收']}、剔除 {n['剔除']}。<b>待定的排在最前</b>。每张卡：先看标题和判定理由，点「Ridi 直达 ↗」看原站，核对「中文译名 / 其它平台 / 衍生」（已尽量预填：虚线框 = 参考译名，绿色胶囊 = 默认勾上，点一下取消；写「请核对」的是程序没把握的），最后点卡片底部「保留 / 删除」；每张卡都会显示「评论（来源：Ridi）共抓取 N 条…」折叠区，点开能看抽样原文或命中证据；没把握就空着（空着=先不动）。</p>
{src_note}
{empty_tip}<div class="tip">审核口径：<b>题材</b>看叙事重心是不是「人/脑洞机制」，全是建国打仗外交就删；<b>封面主视觉出现女性角色 → 直接删，不用看内容</b>；老书/修订版/新出电子书口碑低先留着观察。<br>审完点底部<b>「导出书库」</b>，会下载 <b>books.json</b>、<b>books.js</b> 和 <b>reviewed.json</b>（前两个是书库，已把「保留」的书连同你核对过的中文译名、其它平台链接、衍生并进现有 {len(lib)} 本里；reviewed.json 记你点过「删除」的书，回收站靠它）。把它们一起传到 GitHub 仓库根目录覆盖即可；不想自己传就点「复制删除名单」把结果发出来。</div>
{watch_html(watch_info)}
<div class="chips" id="chips">
  <button class="chip on" data-f="all">全部 ({len(rows)})</button>
  <button class="chip" data-f="wait">待定 ({n['待定']})</button>
  <button class="chip" data-f="keep">收/优先收 ({n['收'] + n['优先收']})</button>
  <button class="chip" data-f="drop">剔除 ({n['剔除']})</button>
  <button class="chip" data-f="undecided">还没标的</button>
  <button class="chip" data-f="del">已标删除</button>
  <button class="chip" data-f="nozh">没填译名</button>
</div>
{ai_box_html}
<div id="cands">
{body}
</div>
{pending_html}
{recycle_html}
</div>
<div class="bar"><div class="in">
  <span>已<span class="lm">标</span>删除 <b id="cnt">0</b> 本</span>
  <span id="ids"></span>
  <button id="bulkkeep" title="把所有「收 / 优先收」的书一次标成保留">批量保留「收/优先收」</button>
  <button id="export" title="下载 3 个文件：books.json、books.js、reviewed.json，一起传到仓库根目录">导出书库（3 个文件）</button>
  <button id="copy" title="复制「删除：书号, 书号」，不想自己传文件就把这个发出来">复制删除名单</button>
  <button id="clr" title="一键抹掉本页所有保留 / 删除标记">清空标记</button>
</div></div>
<script id="lib-json" type="application/json">{lib_json}</script>
<script id="cand-json" type="application/json">{cand_json}</script>
<script id="zh-json" type="application/json">{zh_json}</script>
<script id="vocab-json" type="application/json">{vocab_json}</script>
<script id="pack-json" type="application/json">{pack_json}</script>
<script id="dec-json" type="application/json">{dec_json}</script>
{SCRIPT}
</body>
</html>"""
    Path(out_path).write_text(page, encoding="utf-8")
    print(f"[review] 已写出 {out_path}：{len(rows)} 本（待定 {n['待定']} / 收 {n['收'] + n['优先收']} / 剔除 {n['剔除']}）")


# ============================ 三、主流程 ============================

def main():
    # 本地 Windows 把输出接到管道/文件时默认是 GBK，打印韩文书名会直接 UnicodeEncodeError；统一成 UTF-8
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=30, help="本次抓多少本【新】候选（默认 30）")
    ap.add_argument("--period", default="WEEKLY", choices=["DAILY", "WEEKLY", "MONTHLY"])
    ap.add_argument("--status", default="completed", choices=["completed", "any"],
                    help="completed=只抓已完结（默认，剧情定型不会后续翻车）；any=连载中也抓")
    ap.add_argument("--offset", type=int, default=0, help="从榜单第几本开始看（默认 0）")
    ap.add_argument("--books", default="books.json", help="现有书库，已收录的书跳过")
    ap.add_argument("--seen", default="screen/seen_ids.json", help="已抓过的书号记录，跳过")
    ap.add_argument("--decisions", default="reviewed.json",
                    help="审核决定记录（仓库根目录 reviewed.json，导出书库时一并下载上传；回收站只收里面 state=del 的书）")
    ap.add_argument("--review-pages", type=int, default=2, help="每本抓几页低分评论（每页 20 条，默认 2 页=40 条）")
    ap.add_argument("--review-weak-pages", type=int, default=5,
                    help="评分人数 <80 的书，低分评论最多抓几页（默认 5 页=100 条，抓完为止）")
    ap.add_argument("--review-recent-pages", type=int, default=1,
                    help="每本另抓几页最新评论（sort=recent，每页 20 条，默认 1 页）")
    ap.add_argument("--review-like-pages", type=int, default=1,
                    help="每本另抓几页最多点赞评论（sort=like，每页 20 条，默认 1 页；0=不抓）")
    ap.add_argument("--watch-batch", type=int, default=10,
                    help="每轮复评抽检几本在库连载书（只提醒不改库；0=关闭抽检，默认 10）")
    ap.add_argument("--recheck", type=int, default=0,
                    help="把档案里最近抓过的 N 本重新按完整候选审一遍（上一轮没审完 / 审核页过期时用；0=不重审）")
    ap.add_argument("--no-cross", action="store_true", help="不去 Naver / KakaoPage 搜同名作品（默认会搜）")
    ap.add_argument("--platform-pages", type=int, default=1,
                    help="跨平台评论补抓页数：同名同作者的 KakaoPage（最新+最多赞 各 N 页，25 条/页）/"
                         "Naver Series（最新 N 页，30 条/页 + 有回复的主帖前 3 条回复）；0 = 不抓（默认 1）")
    ap.add_argument("--no-author", action="store_true",
                    help="不查作者其他作品（默认会对 待定/收/优先收 的候选查作者历史；言情分类→标红并降为待定）")
    ap.add_argument("--no-mt", action="store_true", help="不用机器翻译预填中文书名（默认 zh_hints.json 里没有的书会机器翻译）")
    ap.add_argument("--rules", default="screen/filter_rules.mjs")
    ap.add_argument("--out", default="review.html")
    a = ap.parse_args()

    here = Path(__file__).resolve().parent
    rules = Path(a.rules) if Path(a.rules).exists() else (here / "filter_rules.mjs")
    if not rules.exists():
        sys.exit(f"找不到规则引擎 {rules}")

    # ① 抓取。0 本新候选不算失败：照常抽检、出一页说明，工作流不会再因为「榜单都抓过了」亮红叉
    src = collect_candidates(a)
    if not src["candidates"]:
        print("[notice] 这一轮没有抓到新候选（榜单里的书都收录或抓过了）：换 period=DAILY / MONTHLY，或把 offset 往后翻再跑；"
              "上一轮没审完 / 审核页过期，就把 recheck 填成 30 重跑")

    tmp = Path(tempfile.mkdtemp(prefix="screen_"))
    cand_path, scr_path = tmp / "candidates.json", tmp / "screened.json"
    cand_path.write_text(json.dumps(src, ensure_ascii=False, indent=1), encoding="utf-8")

    # ② 规则粗筛（node）
    r = subprocess.run(["node", str(rules), "--input", str(cand_path), "--out", str(scr_path)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        sys.exit(f"规则引擎运行失败:\n{r.stdout}\n{r.stderr}")
    print("[rules]", (r.stdout or "").strip().splitlines()[-1] if r.stdout.strip() else "ok")
    screened = json.loads(scr_path.read_text(encoding="utf-8"))

    # ②b 作者历史作品核查（只查 待定/收/优先收）：其他作品分类含言情/BL/GL → 标红 + 收/优先收 降为待定；
    #     仅 19禁（非言情分类）→ 标黄提示不降级。失败只警告，不影响主流程。
    if not a.no_author:
        try:
            dropped = set(src.get("dropped_plats") or [])
            if a.no_cross:
                dropped |= {"NaverSeries", "KakaoPage"}
            author_check(src["candidates"], screened.get("items", []), dropped)
        except Exception as e:
            print(f"[warn] 作者历史作品核查失败（不影响主流程）: {e}")

    # ③ 审核页（把现有书库嵌进去，审完可直接导出新的 books.json / books.js）
    lib = []
    try:
        lib = load_books(a.books)
    except Exception as e:
        print(f"[warn] 读取现有书库失败，导出会把书库当空: {e}")

    # ④ 候选档案（回收站）+ 在库连载书轮转抽检（复评提醒），都写回同一个 seen_ids.json，由工作流自动 commit
    state = load_state(a.seen)
    have = set(state["ids"])
    state["ids"] = list(state["ids"]) + [i for i in (src["new_ids"] + (src.get("extra_ids") or [])) if i not in have]
    # 同一本书的两个书号并成一条：被并掉的旧档案条目删掉，只留这一轮审的那个
    for old_id in (src.get("superseded") or {}):
        state["archive"].pop("ridi:" + str(old_id), None)
    archive_candidates(state, src["candidates"], screened.get("items", []))
    cur_ids = [c.get("ridi_id") for c in src["candidates"]]
    decisions = load_decisions(a.decisions)   # 只采信 reviewed.json 里点过删除的；没有文件也不影响
    recycle, pending = archive_lists(state, lib, cur_ids, decisions)
    watch_info = None
    if a.watch_batch > 0:
        try:
            watch_info = watch_scan(a, state, lib, batch=a.watch_batch)
        except Exception as e:
            print(f"[warn] 复评抽检失败（不影响审核页）: {e}")
    build_review_html(src, screened, a.out, lib, recycle=recycle, watch_info=watch_info,
                      decisions=decisions, pending=pending)
    # ⑤ 审核页落盘之后才写状态：中途任何一步失败都不记「已抓过」，下一轮会把这些书重新当候选
    save_state(a.seen, state)
    print(f"[archive] 候选档案共 {len(state.get('archive') or {})} 本；回收站（你删过的）{len(recycle)} 本；搁置区（没标的）{len(pending)} 本")


if __name__ == "__main__":
    main()
