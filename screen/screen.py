#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一站式脚本：抓候选 → 规则粗筛 → 生成审核页 review.html

  python3 screen/screen.py --count 30 --period WEEKLY --out review.html

做的事：
  ① 从 Ridi「판타지 웹소설」榜单接口取候选（跳过 books.json 已收录 + seen_ids.json 抓过的）
  ② 逐本抓 评分分布 + 低分评论（按评分从低到高）
  ③ 调 node 跑 filter_rules.mjs 规则引擎（v1.4）
  ④ 把结果写成一张可点击的审核页 review.html（蓝色「Ridi 直达 ↗」+ 保留/删除按钮）
"""
import argparse
import html
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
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
    """三级抓取：① 标准库直连 → ② curl_cffi（浏览器 TLS 指纹）→ ③ r.jina.ai 阅读器兜底。"""
    last = None
    try:
        req = urllib.request.Request(url, headers=HDRS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
        if txt.lstrip().startswith("{"):
            return txt
        last = RuntimeError("直连返回的不是 JSON（可能被 Cloudflare 拦截）")
    except Exception as e:
        last = e
    try:
        from curl_cffi import requests as creq  # type: ignore
        r = creq.get(url, headers=HDRS, impersonate="chrome", timeout=timeout)
        if r.status_code == 200 and r.text.lstrip().startswith("{"):
            return r.text
        last = RuntimeError(f"curl_cffi HTTP {r.status_code}")
    except Exception as e:
        if last is None:
            last = e
    try:
        req = urllib.request.Request("https://r.jina.ai/" + url,
                                     headers={"User-Agent": UA, "Accept": "text/plain"})
        with urllib.request.urlopen(req, timeout=timeout + 40) as r:
            txt = r.read().decode("utf-8", "replace")
        if "{" in txt:
            return txt[txt.find("{"): txt.rfind("}") + 1]
        last = RuntimeError("jina 返回内容里没有 JSON")
    except Exception as e:
        last = e
    raise last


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


def known_from_books(books_path):
    """现有书库（books.json）已收录的 Ridi 书号 + 韩文书名（防跨平台重复）。"""
    p = Path(books_path) if books_path else None
    if not p or not p.exists():
        return set(), set()
    data = json.loads(p.read_text(encoding="utf-8"))
    ids, titles = set(), set()
    for b in data if isinstance(data, list) else data.get("books", []):
        for u in ([b.get("url")] + list(b.get("urls") or [])):
            if not u:
                continue
            m = re.search(r"ridibooks\.com/(?:library/)?books/(\d+)", str(u))
            if m:
                ids.add(m.group(1))
        nt = norm_title(b.get("title_ko"))
        if nt:
            titles.add(nt)
    return ids, titles


def load_seen(path):
    p = Path(path) if path else None
    if p and p.exists():
        try:
            return set(json.loads(p.read_text(encoding="utf-8")).get("ids", []))
        except Exception:
            return set()
    return set()


def save_seen(path, ids):
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ids = list(dict.fromkeys(ids))[-3000:]
    p.write_text(json.dumps({"updated_at": datetime.now(KST).strftime("%Y-%m-%d"),
                             "ids": ids}, ensure_ascii=False, indent=0), encoding="utf-8")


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


def fetch_reviews(book_id, pages=2, per_page=20, sleep_s=0.25):
    """按评分从低到高抓评论（sort=rating_asc），拿低分差评文本 + 评分分布 summary。"""
    out, summary = [], {}
    for page in range(1, pages + 1):
        j = http_json(f"{API}/v2/books/{book_id}/reviews?limit={per_page}&sort=rating_asc&page={page}")
        d = j.get("data") or {}
        if page == 1:
            summary = d.get("summary") or {}
        for r in (d.get("reviews") or []):
            text = (r.get("content") or "").strip()
            if not text:
                continue
            out.append({"text": text, "likes": int(r.get("likeCount") or 0), "rating": r.get("rating")})
        if not (d.get("pagination") or {}).get("hasMore"):
            break
        time.sleep(sleep_s)
    return out, summary


def to_candidate(book, rank, reviews, summary):
    bid = str(book.get("book_id"))
    cats = [c.get("name") for c in (book.get("categories") or []) if c.get("name")]
    cat_path = " > ".join([c for c in cats if c != "판타지 웹소설"]) or "판타지 웹소설"
    intro = book.get("introduction") or {}
    desc = (intro.get("description") or "").strip() if isinstance(intro, dict) else ""
    dist = summary.get("buyerRatingDistribution")
    count, avg = dist_to_stats(book.get("ratings"))
    if not count and dist:
        count = sum(int(x or 0) for x in dist)
        avg = round(sum((i + 1) * int(x or 0) for i, x in enumerate(dist)) / count, 3) if count else None
    ratings = []
    if count and avg is not None:
        ratings.append({"platform": "ridi", "avg": avg, "scale": 5, "count": count,
                        "dist": ([int(x or 0) for x in dist] if isinstance(dist, list) and len(dist) == 5 else None),
                        "primary": True})
    serial = book.get("serial") or {}
    authors = [a.get("name") for a in (book.get("authors") or []) if a.get("name")]
    return {
        "id": bid,
        "ridi_id": bid,
        "url": f"https://ridibooks.com/books/{bid}",
        "rank": rank,
        "title_ko": (serial.get("title") or book.get("title") or "").strip(),
        "title_zh": "",
        "authors": authors,
        "publisher": (book.get("publisher") or {}).get("name", ""),
        "category": cat_path,
        "categories": cats,
        "publish_date": str(book.get("publication_date") or "")[:10],
        "description": desc,
        "episodes": serial.get("total"),
        "completed": serial.get("completion"),
        "is_set": bool(book.get("set")),
        "ratings": ratings,
        "rating_summary": summary or None,
        "reviews": reviews,
    }


def collect_candidates(a):
    known, known_titles = known_from_books(a.books)
    seen = load_seen(a.seen)
    skip = known | seen
    picked, rank, offset, empty_pages = [], a.offset, a.offset, 0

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
            if bid in skip or norm_title(title) in known_titles or norm_title(b.get("title")) in known_titles:
                continue
            picked.append((b, rank))
            got_new += 1
            if len(picked) >= a.count:
                break
        offset += len(books)
        empty_pages = empty_pages + 1 if got_new == 0 else 0
        time.sleep(0.3)

    print(f"[fetch] 榜单池扫描到第 {offset} 本，选出 {len(picked)} 本新候选（跳过已收录 {len(known)} 本 / 已抓过 {len(seen)} 本）")

    cands = []
    for i, (b, rk) in enumerate(picked, 1):
        bid = str(b.get("book_id"))
        try:
            reviews, summary = fetch_reviews(bid, pages=a.review_pages)
        except Exception as e:
            print(f"  ! {bid} 评论抓取失败，跳过评论: {e}")
            reviews, summary = [], {}
        c = to_candidate(b, rk, reviews, summary)
        cands.append(c)
        q = c["ratings"][0] if c["ratings"] else None
        print(f"  [{i:>2}/{len(picked)}] #{rk} {c['title_ko']} | {c['category']} | "
              f"{'评分 %.2f/%d人' % (q['avg'], q['count']) if q else '无评分'} | 评论 {len(reviews)}条 | {c['publish_date']}")
        time.sleep(0.25)

    save_seen(a.seen, list(seen) + [c["ridi_id"] for c in cands])
    return {
        "fetched_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "source": {"platform": "ridi", "category": "1750 판타지 웹소설", "period": a.period, "offset": a.offset},
        "candidates": cands,
    }


# ============================ 二、生成审核页 ============================

VERDICT_ORDER = {"待定": 0, "优先收": 1, "收": 2, "剔除": 3}
VERDICT_CLASS = {"待定": "v-wait", "优先收": "v-keep", "收": "v-keep", "剔除": "v-drop"}


def esc(s):
    return html.escape(str(s or ""), quote=True)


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
body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.65 "Microsoft YaHei","PingFang SC",system-ui,sans-serif;padding-bottom:96px}
.wrap{max-width:900px;margin:0 auto;padding:20px 14px 10px}
h1{font-size:22px;margin:0 0 6px}
.lead{color:var(--sub);font-size:14px;margin:0 0 14px}
.tip{background:#fff8e6;border:1px solid #f3dfae;border-radius:8px;padding:10px 12px;font-size:13px;color:#66511a;margin-bottom:14px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px}
.chip{border:1px solid var(--line);background:#fff;border-radius:999px;padding:4px 12px;font-size:13px;cursor:pointer;color:#334}
.chip.on{background:#1c2430;color:#fff;border-color:#1c2430}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 14px 12px;margin-bottom:12px}
.card.mark-del{border-color:#e3a5a5;background:#fff7f7}
.card.mark-keep{border-color:#a9d6bb;background:#f5fbf7}
.head{display:flex;gap:10px;align-items:flex-start}
.num{width:26px;height:26px;flex:0 0 26px;border-radius:50%;background:#e8edf4;color:#42526e;font-size:13px;display:flex;align-items:center;justify-content:center;margin-top:2px}
.tko{font-size:17px;font-weight:700}
.sub{color:var(--sub);font-size:13px;margin-top:1px}
.id{font-weight:400;color:#8a97a6;font-size:12px;margin-left:4px}
.badge{display:inline-block;font-size:12px;font-weight:600;border-radius:5px;padding:1px 8px;margin-left:6px;vertical-align:2px}
.v-wait{background:#fff1d6;color:#8a5a00}
.v-keep{background:#e6f6ec;color:#1b6b41}
.v-drop{background:#fdecec;color:#b3261e}
.stats{font-size:13px;color:#334;padding-left:36px}
.why{font-size:13px;color:#3d4b5c;background:#f4f6f9;border-radius:6px;padding:8px 10px;margin:8px 0 8px}
.why b{color:#1c2430}
.ev{font-size:12.5px;color:#4a5a6a;background:#fbfbfc;border:1px dashed #e1e6ec;border-radius:6px;padding:6px 10px;margin:0 0 10px}
.ev div{margin:1px 0}
.ev .k{color:#8a97a6}
.links{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
a.go{color:var(--blue);text-decoration:underline;font-weight:600;font-size:14px;background:#eef4ff;border:1px solid #cbdcff;border-radius:6px;padding:5px 11px}
a.go:visited{color:#5b3fc4}
.decide{display:flex;gap:8px}
.btn{border:1px solid var(--line);background:#fff;border-radius:7px;padding:6px 16px;font-size:14px;cursor:pointer}
.btn.keep.on{background:var(--green);border-color:var(--green);color:#fff}
.btn.del.on{background:var(--red);border-color:var(--red);color:#fff}
.bar{position:fixed;left:0;right:0;bottom:0;background:#1c2430;color:#fff;padding:10px 14px;font-size:14px}
.bar .in{max-width:900px;margin:0 auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.bar button{border:0;border-radius:7px;padding:7px 14px;font-size:14px;cursor:pointer}
#copy{background:#4c8dff;color:#fff;font-weight:600}
#clr{background:#3a4556;color:#fff}
#ids{color:#ffd68a;font-family:Consolas,monospace;font-size:13px;max-width:100%;word-break:break-all}
"""

SCRIPT = """
<script>
(function(){
  var KEY='screen-review-v1';
  var st={}; try{ st=JSON.parse(localStorage.getItem(KEY)||'{}'); }catch(e){}
  var cards=[].slice.call(document.querySelectorAll('.card'));
  function save(){ localStorage.setItem(KEY, JSON.stringify(st)); }
  function render(){
    var del=[];
    cards.forEach(function(c){
      var id=c.dataset.id, v=st[id];
      c.classList.toggle('mark-del', v==='del');
      c.classList.toggle('mark-keep', v==='keep');
      c.querySelectorAll('.btn').forEach(function(b){ b.classList.toggle('on', b.dataset.v===v); });
      if(v==='del') del.push(id);
    });
    document.getElementById('cnt').textContent=del.length;
    document.getElementById('ids').textContent=del.length? del.join(' 、 '):'';
  }
  cards.forEach(function(c){
    c.querySelectorAll('.btn').forEach(function(b){
      b.addEventListener('click', function(){
        var id=c.dataset.id;
        if(st[id]===b.dataset.v) delete st[id]; else st[id]=b.dataset.v;
        save(); render();
      });
    });
  });
  document.getElementById('clr').addEventListener('click', function(){
    if(confirm('清空所有标记？')){ st={}; save(); render(); }
  });
  document.getElementById('copy').addEventListener('click', function(){
    var ids=cards.filter(function(c){return st[c.dataset.id]==='del';}).map(function(c){return c.dataset.id;});
    if(!ids.length){ alert('还没有标删除的书'); return; }
    var txt='删除：'+ids.join(', '), btn=this;
    function done(){ btn.textContent='已复制 ✓'; setTimeout(function(){btn.textContent='复制删除名单';},1500); }
    if(navigator.clipboard&&navigator.clipboard.writeText){ navigator.clipboard.writeText(txt).then(done,function(){
      var t=document.createElement('textarea');t.value=txt;document.body.appendChild(t);t.select();document.execCommand('copy');t.remove();done();}); }
    else{ var t=document.createElement('textarea');t.value=txt;document.body.appendChild(t);t.select();document.execCommand('copy');t.remove();done(); }
  });
  var chips=[].slice.call(document.querySelectorAll('.chip'));
  chips.forEach(function(ch){ ch.addEventListener('click', function(){
    chips.forEach(function(x){x.classList.remove('on');}); ch.classList.add('on');
    var f=ch.dataset.f;
    cards.forEach(function(c){
      var v=c.dataset.v, mk=st[c.dataset.id], show=true;
      if(f==='wait') show=v==='待定';
      else if(f==='keep') show=(v==='收'||v==='优先收');
      else if(f==='drop') show=v==='剔除';
      else if(f==='undecided') show=!mk;
      else if(f==='del') show=mk==='del';
      c.style.display=show?'':'none';
    });
  }); });
  render();
})();
</script>"""


def card_html(i, c, s):
    v = s.get("verdict", "")
    q = s.get("quality") or {}
    sig = q.get("signals") or {}
    rating = (c.get("ratings") or [{}])[0]
    evidence = flat_evidence(s)
    hits = []
    for tag, key in (("文笔", "writingHits"), ("套路", "clicheHits"), ("更新", "updateHits")):
        for line in (q.get(key) or [])[:3]:
            hits.append(f'<div><span class="k">{tag}</span> {esc(line)}</div>')
    ev_html = ""
    if evidence or hits:
        ev_html = '<div class="ev">' + "".join(f'<div><span class="k">命中</span> {esc(x)}</div>' for x in evidence[:4]) + "".join(hits) + "</div>"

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
        low = ""
        dist = rating.get("dist")
        if dist and sum(dist):
            low = f'，1~2 星占比 {round((dist[0] + dist[1]) * 100 / sum(dist), 1)}%'
        stats = (f'<div class="stats">Ridi 评分 <b>{rating["avg"]:.2f}</b> / 5（{rating["count"]} 人{low}）'
                 + (f'；贝叶斯修正后 <b>{sig["shrunk"]}</b>' if sig.get("shrunk") is not None else "") + "</div>")
    else:
        stats = '<div class="stats">Ridi 暂无评分</div>'

    old_flag = ' <span class="badge v-wait">老书/修订版</span>' if sig.get("old_reissue") else ""
    return f"""
<article class="card" data-id="{esc(c.get('ridi_id'))}" data-v="{esc(v)}">
  <div class="head">
    <div class="num">{i}</div>
    <div>
      <div class="tko">{esc(c.get('title_ko'))}<span class="id">#{esc(c.get('ridi_id'))}</span>
        <span class="badge {VERDICT_CLASS.get(v, 'v-wait')}">{esc(v)} · {esc(s.get('code'))}</span>{old_flag}
      </div>
      <div class="sub">{' · '.join(meta_bits)}</div>
    </div>
  </div>
  {stats}
  <div class="why"><b>为什么是这个判定：</b>{esc(s.get('reason'))}</div>
  {ev_html}
  <div class="links"><a class="go" href="{esc(c.get('url'))}" target="_blank" rel="noopener noreferrer">Ridi 直达 ↗</a></div>
  <div class="decide">
    <button class="btn keep" data-v="keep">保留</button>
    <button class="btn del" data-v="del">删除</button>
  </div>
</article>"""


def build_review_html(src, screened, out_path):
    cands = src.get("candidates", [])
    items = screened.get("items", [])
    rows = [(VERDICT_ORDER.get(s.get("verdict"), 9), c, s) for c, s in zip(cands, items)]
    rows.sort(key=lambda x: x[0])
    body = "".join(card_html(i, c, s) for i, (_, c, s) in enumerate(rows, 1))
    n = {k: sum(1 for _, _, s in rows if s.get("verdict") == k) for k in ("待定", "收", "优先收", "剔除")}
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
<p class="lead">抓取时间 {esc(src.get('fetched_at'))} ｜ 规则版本 {esc(screened.get('rules_version'))} ｜ 共 {len(rows)} 本：待定 {n['待定']}、收/优先收 {n['收'] + n['优先收']}、剔除 {n['剔除']}。<b>待定的排在最前</b>，点蓝色「Ridi 直达 ↗」看原站，再点「保留 / 删除」；没把握就空着（空着=先不动）。</p>
<div class="tip">审核口径：<b>题材</b>看叙事重心是不是「人/脑洞机制」，全是建国打仗外交就删；<b>封面主视觉出现女性角色 → 直接删，不用看内容</b>；老书/修订版/新出电子书口碑低先留着观察。底部点「复制删除名单」把结果整行发出来即可。</div>
<div class="chips" id="chips">
  <button class="chip on" data-f="all">全部 ({len(rows)})</button>
  <button class="chip" data-f="wait">待定 ({n['待定']})</button>
  <button class="chip" data-f="keep">收/优先收 ({n['收'] + n['优先收']})</button>
  <button class="chip" data-f="drop">剔除 ({n['剔除']})</button>
  <button class="chip" data-f="undecided">还没标的</button>
  <button class="chip" data-f="del">已标删除</button>
</div>
{body}
</div>
<div class="bar"><div class="in">
  <span>已标删除 <b id="cnt">0</b> 本</span>
  <span id="ids"></span>
  <button id="copy">复制删除名单</button>
  <button id="clr">清空标记</button>
</div></div>
{SCRIPT}
</body>
</html>"""
    Path(out_path).write_text(page, encoding="utf-8")
    print(f"[review] 已写出 {out_path}：{len(rows)} 本（待定 {n['待定']} / 收 {n['收'] + n['优先收']} / 剔除 {n['剔除']}）")


# ============================ 三、主流程 ============================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=30, help="本次抓多少本【新】候选（默认 30）")
    ap.add_argument("--period", default="WEEKLY", choices=["DAILY", "WEEKLY", "MONTHLY"])
    ap.add_argument("--offset", type=int, default=0, help="从榜单第几本开始看（默认 0）")
    ap.add_argument("--books", default="books.json", help="现有书库，已收录的书跳过")
    ap.add_argument("--seen", default="screen/seen_ids.json", help="已抓过的书号记录，跳过")
    ap.add_argument("--review-pages", type=int, default=2, help="每本抓几页低分评论（每页 20 条）")
    ap.add_argument("--rules", default="screen/filter_rules.mjs")
    ap.add_argument("--out", default="review.html")
    a = ap.parse_args()

    here = Path(__file__).resolve().parent
    rules = Path(a.rules) if Path(a.rules).exists() else (here / "filter_rules.mjs")
    if not rules.exists():
        sys.exit(f"找不到规则引擎 {rules}")

    # ① 抓取
    src = collect_candidates(a)
    if not src["candidates"]:
        sys.exit("这一轮没有抓到新候选（榜单里的书都收录或抓过了），可以把 count 调小或换 period=DAILY 再试")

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

    # ③ 审核页
    build_review_html(src, screened, a.out)


if __name__ == "__main__":
    main()
