// 自动更新韩文小说连载状态（连载 / 完结 / 停更）
// 数据源：books.json 中的 url / urls（RidiBooks、KakaoPage、Naver Series 官方页；Ridi 作品页被拦时改用 Ridi 接口）
// 规则（方案 B）：
//   1. 官方标完结 -> 完结
//   2. 官方标休载（Naver 휴재 标签 / Ridi # 휴재 标签） -> 停更
//   3. 有固定连载周期：超过 14 天无正篇更新 -> 停更，否则连载
//      无固定连载周期：超过 30 天无正篇更新 -> 停更，否则连载
//   4. 抓取或解析失败时【保留原状态】，绝不把「抓不到」当成停更或完结。
//   5. 恢复更新后，下一轮会自动改回连载（双向自纠）。
// 本脚本不修改除 status 和 updated_at 以外的任何字段（updated_at 仅在 status 实际变化时刷新）。

import { readFileSync, writeFileSync, existsSync, realpathSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { resolve } from 'node:path';
import { normDate } from './sync.mjs';

const BASE_PATH = resolve(process.cwd(), 'books.json');
const JS_PATH = resolve(process.cwd(), 'books.js');
const FETCH_TIMEOUT_MS = 25000;
// Ridi 作品页在 GitHub Actions 上会被 Cloudflare 拦（403），要靠接口兜底；但接口从机房直连经常卡住，
// 所以给接口的时间短、不重试，连续失败几次就熔断，别让 145 本书每本都干等
const API_TIMEOUT_MS = 8000;
const API_FUSE_LIMIT = 3;
// 整轮时间预算：超过就不再查新的书，把已经查到的写回去（job 上限 15 分钟，留出提交的时间）
const TIME_BUDGET_MINUTES = 11;
const ridiStats = { page: 0, api: 0, apiFails: 0, jina: 0, jinaFails: 0 };
let kakaoDumpedFull = false;   // 卡考封面字段没认出来时打一行原始值（每轮只打一次）
const MAX_RETRIES = 3;

// 可调阈值（单位：天）
export const THRESHOLD_FIXED_DAYS = 14;
export const THRESHOLD_IRREGULAR_DAYS = 30;

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36';

export function isDryRun() {
  return process.env.DRY_RUN === '1' || process.argv.includes('--dry-run');
}

async function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

async function fetchText(url, extraHeaders = {}, timeoutMs = FETCH_TIMEOUT_MS, retries = MAX_RETRIES) {
  let lastErr;
  for (let attempt = 1; attempt <= retries; attempt++) {
    try {
      const res = await fetch(url, {
        headers: {
          'User-Agent': UA,
          'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.8',
          ...extraHeaders,
        },
        redirect: 'follow',
        signal: AbortSignal.timeout(timeoutMs),
      });
      if (res.status === 403) {
        throw new Error('HTTP 403 (禁止访问/人机验证，不重试)');
      }
      if (res.status === 404) {
        throw new Error(`HTTP 404 (永久失效，不重试)`);
      }
      if (res.status === 429 || res.status >= 500) {
        throw new Error(`HTTP ${res.status}`);
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return await res.text();
    } catch (e) {
      lastErr = e;
      // 404 这类明确不存在的页面直接抛出，不浪费时间重试
      if (String(e.message).includes('不重试')) throw e;
      if (attempt < retries) await sleep(1500 * attempt);
    }
  }
  throw lastErr || new Error('请求失败');
}

// 从 URL 列表中识别三平台链接，按优先级排序。
// 实测卡考与 Naver 在 GitHub Actions 直连畅通，且结论与 Ridi 交叉验证一致；
// Ridi 网页有 Cloudflare 浏览器指纹挑战，因此优先查卡考/Naver，仅在 Ridi 独占或前两源失败时查 Ridi。
export function extractSourceLinks(book) {
  const raw = [];
  if (Array.isArray(book.urls)) raw.push(...book.urls);
  if (book.url) raw.push(book.url);

  const found = { RidiBooks: [], KakaoPage: [], NaverSeries: [] };
  for (const u of raw) {
    const s = String(u || '').trim();
    let m;
    if ((m = s.match(/ridibooks\.com\/(?:library\/)?books\/(\d+)/))) {
      const id = m[1];
      if (!found.RidiBooks.some(x => x.id === id)) {
        found.RidiBooks.push({ platform: 'RidiBooks', id, url: `https://ridibooks.com/books/${id}` });
      }
    } else if ((m = s.match(/page\.kakao\.com\/content\/(\d+)/)) || (m = s.match(/[?&]series_id=(\d+)/))) {
      const id = m[1];
      if (!found.KakaoPage.some(x => x.id === id)) {
        found.KakaoPage.push({ platform: 'KakaoPage', id, url: `https://page.kakao.com/content/${id}` });
      }
    } else if ((m = s.match(/series\.naver\.com\/[^?\s]*\?[^\s]*productNo=(\d+)/)) || (m = s.match(/productNo=(\d+)/))) {
      const id = m[1];
      if (!found.NaverSeries.some(x => x.id === id)) {
        found.NaverSeries.push({ platform: 'NaverSeries', id, url: `https://series.naver.com/novel/detail.series?productNo=${id}` });
      }
    }
  }

  const order = ['KakaoPage', 'NaverSeries', 'RidiBooks'];
  return order.flatMap(p => found[p]);
}

function stripHtml(html) {
  return html
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, ' ')
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/\s+/g, ' ');
}

function findRecursive(root, predicate, maxDepth = 25) {
  const stack = [{ node: root, d: 0 }];
  while (stack.length) {
    const { node, d } = stack.pop();
    if (!node || typeof node !== 'object' || d > maxDepth) continue;
    if (!Array.isArray(node) && predicate(node)) return node;
    const vals = Array.isArray(node) ? node : Object.values(node);
    for (const v of vals) {
      if (v && typeof v === 'object') stack.push({ node: v, d: d + 1 });
    }
  }
  return null;
}

// ---------------- Ridi ----------------
export function parseRidi(html, id) {
  const text = stripHtml(html);
  let nextData = null;
  const m = html.match(/<script id="__NEXT_DATA__" type="application\/json">([\s\S]*?)<\/script>/);
  if (m) {
    try { nextData = JSON.parse(m[1]); } catch { /* fallback to text */ }
  }

  let info = null;
  if (nextData) {
    const holder = findRecursive(nextData, o => o.information && o.information.series && typeof o.information.series.isCompleted === 'boolean');
    if (holder) info = holder;
  }

  // 完结判断（必须明确拿到官方标识，识别不出就抛错换源，绝不默认当连载）
  let isCompleted = info ? info.information.series.isCompleted : null;
  if (isCompleted === null) {
    if (text.includes('# 연재완결')) isCompleted = true;
    else if (text.includes('# 연재중')) isCompleted = false;
  }
  if (isCompleted === null) {
    throw new Error('未能识别 Ridi 官方连载/完结标识，跳过此源');
  }

  // 官方休载：仅看关键词标签 # 휴재（不匹配公告里的「휴재 안내」）
  const officialHiatus = /#\s*휴재/.test(text);

  // 固定周期文本（如 "매주 (월, 화, 수, 목, 금) 18시"）
  let scheduleText = '';
  if (info && info.notice && Array.isArray(info.notice.schedules)) {
    scheduleText = info.notice.schedules.map(s => String((s && s.title) || '')).join(' ');
  }
  if (!scheduleText) {
    const sm = text.match(/매주\s*\(?[월화수목금토일,\s()~\-]+/);
    if (sm) scheduleText = sm[0];
  }
  const hasFixedSchedule = Boolean(
    scheduleText &&
    !/비정기|불규칙/.test(scheduleText) &&
    (/매일/.test(scheduleText) || /[월화수목금토일]/.test(scheduleText))
  );

  // 最新正篇更新日期：优先 __NEXT_DATA__ 的 publishInfo 中 text=업데이트
  let lastDateStr = '';
  if (nextData) {
    const pubHolder = findRecursive(nextData, o => Array.isArray(o.publishInfo) && o.publishInfo.some(x => x && x.text === '업데이트'));
    if (pubHolder) {
      const item = pubHolder.publishInfo.find(x => x && x.text === '업데이트');
      if (item && item.pubDate) lastDateStr = String(item.pubDate);
    }
  }
  if (!lastDateStr) {
    const dm = text.match(/업데이트\s*(\d{4}\.\d{2}\.\d{2})/);
    if (dm) lastDateStr = dm[1];
  }

  return {
    platform: 'RidiBooks',
    id: String(id),
    isCompleted: isCompleted === true,
    officialHiatus,
    hasFixedSchedule,
    scheduleLabel: scheduleText || '(无)',
    lastMs: parseDateKST(lastDateStr),
    lastDateStr,
    coverUrl: extractCover(ogImage(html)),
  };
}

// ---------------- Ridi 接口（作品页被 Cloudflare 拦下时的兜底；接口没有周课表，按无固定周期算） ----------------
export function parseRidiApi(jsonText, id) {
  const d = (JSON.parse(jsonText) || {}).data || {};
  const md = d.metadata || {};
  const tags = new Set((Array.isArray(d.keywords) ? d.keywords : []).map(k => String((k && k.name) || '').replace(/\s+/g, '')));
  let isCompleted = typeof md.seriesIsComplete === 'boolean' ? md.seriesIsComplete : null;
  if (isCompleted === null) {
    if (tags.has('연재완결')) isCompleted = true;
    else if (tags.has('연재중')) isCompleted = false;
  }
  if (isCompleted === null) throw new Error('Ridi 接口未给出连载/完结标识，跳过此源');
  const raw = String(md.seriesLastVolumeRegisteredAt || '').slice(0, 8);
  const lastDateStr = /^\d{8}$/.test(raw) ? `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}` : '';
  return {
    platform: 'RidiBooks',
    id: String(id),
    isCompleted,
    officialHiatus: tags.has('휴재'),
    hasFixedSchedule: false,
    scheduleLabel: '(接口无课表)',
    lastMs: parseDateKST(lastDateStr),
    lastDateStr,
    coverUrl: extractCover((md.cover || {}).url),
  };
}

// ---------------- Ridi Markdown（作品页被 Cloudflare 拦、接口又不通时的最后兜底：经 r.jina.ai 公共阅读器读取，无需密钥） ----------------
export function parseRidiMarkdown(md, id) {
  if (!md || !md.includes('Markdown Content:')) throw new Error('Ridi Markdown 内容无效');
  const kwPos = md.indexOf('## 이 작품의 키워드');
  const header = kwPos > 0 ? md.slice(0, kwPos) : md.slice(0, 8000);
  const kwSection = kwPos > 0 ? md.slice(kwPos, kwPos + 900) : '';

  // 关键词标签在 Markdown 里无空格，形如 #연재완결 / #연재중 / #휴재
  let isCompleted = null;
  if (kwSection.includes('#연재완결') || kwSection.includes('# 연재완결')) isCompleted = true;
  else if (kwSection.includes('#연재중') || kwSection.includes('# 연재중')) isCompleted = false;
  if (isCompleted === null) throw new Error('Ridi Markdown 未识别到官方连载/完结关键词');

  const officialHiatus = kwSection.includes('#휴재') || kwSection.includes('# 휴재');

  // 周期行：头部区域独立成行的 매주 ... / 매일 ...
  let scheduleLabel = '';
  const sm = header.match(/^\s*\*?\s*(매주[^\n]+)$/m) || header.match(/^\s*\*?\s*(매일[^\n]*)$/m);
  if (sm) scheduleLabel = sm[1].trim();
  const hasFixedSchedule = Boolean(
    scheduleLabel &&
    !/비정기|불규칙/.test(scheduleLabel) &&
    (/매일/.test(scheduleLabel) || /[월화수목금토일]/.test(scheduleLabel))
  );

  // 日期行：形如 "2026.12.25 업데이트"
  let lastDateStr = '';
  const dm = header.match(/(\d{4}\.\d{2}\.\d{2})\s*업데이트/);
  if (dm) lastDateStr = dm[1];

  return {
    platform: 'RidiBooks',
    id: String(id),
    isCompleted,
    officialHiatus,
    hasFixedSchedule,
    scheduleLabel: scheduleLabel || '(无)',
    lastMs: parseDateKST(lastDateStr),
    lastDateStr,
  };
}

// ---------------- KakaoPage ----------------
export function parseKakao(overviewJsonText) {
  const j = JSON.parse(overviewJsonText);
  const c = j && j.result && j.result.content;
  if (!c || !c.series_id) throw new Error('卡考返回缺少作品数据');
  if (c.category !== '웹소설') throw new Error(`卡考链接非小说分类（${c.category || '未知'}），跳过此源`);

  if (c.on_issue !== 'Y' && c.on_issue !== 'N') {
    throw new Error(`卡考 on_issue 字段异常（${c.on_issue}），跳过此源`);
  }
  const isCompleted = c.on_issue === 'N';
  const p = String(c.pub_period || '').trim();
  const hasFixedSchedule = Boolean(p && !/비정기|불규칙/.test(p) && (/매일/.test(p) || /[월화수목금토일]/.test(p)));
  const lastDateStr = String(c.last_slide_added_dt || '').slice(0, 10);
  // 封面：2027-01-01 日志实测 —— content.thumbnail 是一个 40 位的资源 kid 哈希（例 "5oIxI/dJMcafAt0tk/JNjUDemODsPkOiHKChxAZ1"），
  // 不是地址。真实封面 = 固定前缀 + kid，和 Ridi 一样零请求可拼（浏览器抓包 + 热链测试 200 image/jpeg 确认）：
  //   https://page-images.kakaoentcdn.com/download/resource?kid={thumbnail}&filename=o1/dims/resize/384
  // 兼容：如果哪天接口直接给了完整地址（http 开头 / 白名单域名），也照常接受
  // kid 里的 / 不编码：浏览器实际加载的就是原样的 /，而且上面的正则已限定字符集，没有注入风险
  const KAKAO_COVER = kid => `https://page-images.kakaoentcdn.com/download/resource?kid=${kid}&filename=o1/dims/resize/384`;
  let coverUrl = '';
  const th = c.thumbnail;
  if (typeof th === 'string' && th.trim()) {
    const t = th.trim();
    if (/^https?:\/\//i.test(t) || t.startsWith('//')) coverUrl = extractCover(t);
    else if (/^[A-Za-z0-9+/_\-=%.]{10,}$/.test(t)) coverUrl = KAKAO_COVER(t);
  } else if (th && typeof th === 'object') {
    // 对象 / 数组形式：把里面的字符串全扒出来，优先认地址，其次认哈希
    const cands = [];
    const collect = (v, d = 0) => { if (v == null || d > 5) return; if (typeof v === 'string') { cands.push(v.trim()); return; } if (typeof v === 'object') Object.values(v).forEach(x => collect(x, d + 1)); };
    collect(th);
    const direct = cands.map(u => extractCover(u)).find(Boolean);
    if (direct) coverUrl = direct;
    else { const kid = cands.find(s => /^[A-Za-z0-9+/_\-=%.]{10,}$/.test(s)); if (kid) coverUrl = KAKAO_COVER(kid); }
  }
  if (!coverUrl && !kakaoDumpedFull) {
    kakaoDumpedFull = true;
    console.log(`  [kakao] 封面字段没认出来，thumbnail = ${JSON.stringify(c.thumbnail).slice(0, 300)}`);
  }

  return {
    platform: 'KakaoPage',
    id: String(c.series_id),
    isCompleted,
    // 卡考休载由 14/30 天无正篇更新规则兜底识别（pub_period / on_issue 中无稳定休载字段）
    officialHiatus: false,
    hasFixedSchedule,
    scheduleLabel: p || '(无)',
    lastMs: parseDateKST(c.last_slide_added_dt),
    lastDateStr,
    coverUrl,
  };
}

// ---------------- Naver Series ----------------
export async function parseNaver(detailHtml, id, fetchImpl = fetchText) {
  // 优先取作品信息列表 info_lst 的第一个标签值（官方状态位，不受「关联内容」广告链接干扰）
  let statusLabel = '';
  const im = detailHtml.match(/class="[^"]*info_lst[^"]*"[\s\S]{0,300}?<li[^>]*>\s*<span[^>]*>([^<]+)<\/span>/);
  if (im) statusLabel = im[1].trim();
  if (!['완결', '연재중', '휴재'].includes(statusLabel)) {
    // 兜底1：meta description 开头形如 "829 화 완결, ..."
    const mm = detailHtml.match(/<meta[^>]*name="description"[^>]*content="([^"]+)"/i);
    const desc = mm ? mm[1] : '';
    const dm = desc.match(/^\s*\d+\s*화\s+(완결|연재중|휴재)/);
    if (dm) statusLabel = dm[1];
  }
  if (!['완결', '연재중', '휴재'].includes(statusLabel)) {
    // 兜底2：文本「공유 ... 완결/연재중/휴재」短窗口内匹配
    const text = stripHtml(detailHtml);
    const sm = text.match(/공유\s+(?:연관\s*콘텐츠\s+\S+\s+)?(휴재|완결|연재중)\s/);
    if (sm) statusLabel = sm[1];
  }
  if (!['완결', '연재중', '휴재'].includes(statusLabel)) {
    throw new Error('未能识别 Naver 官方状态标签（완결/연재중/휴재），跳过此源');
  }

  const totalMatch = detailHtml.match(/nTotalCount\s*:\s*(\d+)/);
  const totalCount = totalMatch ? Number(totalCountSafe(totalMatch[1])) : 999999;

  let lastMs = null;
  let lastDateStr = '';

  if (statusLabel !== '완결' && statusLabel !== '휴재') {
    // 未完结时去正篇列表接口取最新一话的上架日期
    const listUrl = `https://series.naver.com/novel/volumeList.series?productNo=${encodeURIComponent(id)}&sortOrder=DESC&totalCount=${totalCount}`;
    const raw = await fetchImpl(listUrl);
    const lj = JSON.parse(raw);
    const arr = (lj && lj.resultData) || [];
    if (!arr.length) throw new Error('Naver 正篇列表为空，无法确认更新时间');
    // 按 seriesNo 取最大的一话，防止返回顺序差异
    const latest = arr.reduce((a, b) => ((b.seriesNo || 0) > (a.seriesNo || 0) ? b : a), arr[0]);
    const ds = String(latest.lastVolumeUpdateDate || latest.registerDate || '');
    lastDateStr = ds.slice(0, 10);
    lastMs = parseDateKST(ds);
    if (!lastMs) throw new Error('Naver 正篇日期解析失败');
  }

  return {
    platform: 'NaverSeries',
    id: String(id),
    statusLabelRaw: statusLabel,
    isCompleted: statusLabel === '완결',
    officialHiatus: statusLabel === '휴재',
    // Naver 详情页无稳定公开的周课表字段，未完结统一走 30 天规则
    hasFixedSchedule: false,
    scheduleLabel: statusLabel,
    lastMs,
    lastDateStr,
    coverUrl: extractCover(ogImage(detailHtml)),
  };
}

function totalCountSafe(s) {
  const n = parseInt(s, 10);
  return Number.isFinite(n) && n > 0 ? n : 999999;
}

// ---------------- 封面直链（顺手记：查状态时本来就在问各家平台，从同一个返回里把封面拿出来） ----------------
// 图床域名白名单（和 index.html 的 COVER_SITES 同一批）；协议相对 // 开头的补 https；http 升 https；没有 / 域名不对 → ''
// KakaoPage 的封面在 page-images.kakaoentcdn.com（kid 哈希拼出来的地址）；kakaocdn / kakaopage / daumcdn 是备用图床
export function extractCover(raw) {
  const u = String(raw || '').trim();
  if (!u) return '';
  const full = /^https?:\/\//i.test(u) ? u : 'https:' + u;
  try {
    const p = new URL(full);
    const h = p.hostname.toLowerCase();
    const ok = ['img.ridicdn.net', 'kakaocdn.net', 'kakaoentcdn.com', 'kakaopage.com', 'daumcdn.net', 'pstatic.net', 'naver.net'].some(d => h === d || h.endsWith('.' + d));
    return ok ? full.replace(/^http:\/\//i, 'https://') : '';
  } catch { return ''; }
}
function ogImage(html) {
  const m = /<meta[^>]+property=["']og:image["'][^>]*content=["']([^"']+)["']/i.exec(html)
        || /<meta[^>]+content=["']([^"']+)["'][^>]*property=["']og:image["']/i.exec(html);
  return m ? m[1] : '';
}

export function parseDateKST(s) {
  if (!s) return null;
  const str = String(s).trim();
  let ms = NaN;
  if (/^\d{4}\.\d{2}\.\d{2}$/.test(str)) {
    ms = Date.parse(str.replace(/\./g, '-') + 'T00:00:00+09:00');
  } else if (/^\d{4}-\d{2}-\d{2}$/.test(str)) {
    ms = Date.parse(str + 'T00:00:00+09:00');
  } else if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}/.test(str)) {
    ms = Date.parse(str.replace(' ', 'T') + '+09:00');
  } else {
    ms = Date.parse(str);
  }
  return Number.isFinite(ms) ? ms : null;
}

// 根据抓取结果套用方案 B 规则；信息不足返回 null（表示保留原状态）
export function decideStatus(parsed, nowMs = Date.now()) {
  if (parsed.isCompleted) return { status: '完结', reason: '官方标完结' };
  if (parsed.officialHiatus) return { status: '停更', reason: '官方标休载(휴재)' };
  if (!parsed.lastMs) return null;
  const daysThreshold = parsed.hasFixedSchedule ? THRESHOLD_FIXED_DAYS : THRESHOLD_IRREGULAR_DAYS;
  const diffMs = nowMs - parsed.lastMs;
  const days = diffMs / 86400000;
  const scheduleKind = parsed.hasFixedSchedule ? `有固定周期(${parsed.scheduleLabel})` : `无固定周期(${parsed.scheduleLabel})`;
  if (diffMs > daysThreshold * 86400000) {
    return { status: '停更', reason: `${scheduleKind}，已 ${days.toFixed(1)} 天未更正篇 > ${daysThreshold}天` };
  }
  return { status: '连载', reason: `${scheduleKind}，距今 ${days.toFixed(1)} 天未超 ${daysThreshold}天` };
}

async function fetchOneSource(src) {
  if (src.platform === 'RidiBooks') {
    // 三层兜底：① 作品页直连（有周课表；GitHub 上会被 Cloudflare 403，本机跑没问题）→ ② Ridi 接口（8 秒、不重试、
    // 连续失败 3 次熔断，机房里它经常卡死）→ ③ r.jina.ai 公共阅读器读 Markdown（慢一点但从 GitHub 一直畅通，
    // 以前的版本靠它 6 分半跑完 145 本）。三层全失败才放弃这本书
    const brief = e => String(e && e.message || e).slice(0, 60);
    try {
      const parsed = parseRidi(await fetchText(src.url, {}, 20000), src.id);
      ridiStats.page++;
      return parsed;
    } catch (directErr) {
      if (ridiStats.apiFails < API_FUSE_LIMIT) {
        try {
          const json = await fetchText(`https://api.ridibooks.com/v2/books/${src.id}`, { Accept: 'application/json', Origin: 'https://ridibooks.com', Referer: 'https://ridibooks.com/' }, API_TIMEOUT_MS, 1);
          const parsed = parseRidiApi(json, src.id);
          parsed.viaApi = true;
          ridiStats.api++;
          return parsed;
        } catch (apiErr) {
          ridiStats.apiFails++;
          if (ridiStats.apiFails === API_FUSE_LIMIT) console.log(`  ! Ridi 接口连续失败 ${API_FUSE_LIMIT} 次，本轮后面不再试接口（改走 jina 镜像）`);
        }
      }
      try {
        const md = await fetchText(`https://r.jina.ai/${src.url}`, { Accept: 'text/plain, */*' }, 20000, 1);
        const parsed = parseRidiMarkdown(md, src.id);
        parsed.viaJina = true;
        ridiStats.jina++;
        return parsed;
      } catch (jinaErr) {
        ridiStats.jinaFails++;
        throw new Error(`作品页 / 接口 / 镜像三层都没取到（页: ${brief(directErr)}；接口: ${ridiStats.apiFails >= API_FUSE_LIMIT ? '已熔断跳过' : '失败'}；镜像: ${brief(jinaErr)}）`);
      }
    }
  }
  if (src.platform === 'KakaoPage') {
    const url = `https://bff-page.kakao.com/api/gateway/api/v1/content/overview?series_id=${encodeURIComponent(src.id)}`;
    const txt = await fetchText(url, { Origin: 'https://page.kakao.com', Referer: 'https://page.kakao.com/' });
    return parseKakao(txt);
  }
  if (src.platform === 'NaverSeries') {
    const html = await fetchText(src.url);
    return await parseNaver(html, src.id);
  }
  throw new Error('未知平台');
}

async function evaluateBook(book, nowMs) {
  const sources = extractSourceLinks(book);
  if (!sources.length) return { ok: false, oldStatus: book.status, error: 'books.json 中无可用三平台链接' };

  const errs = [];
  for (const src of sources) {
    try {
      const parsed = await fetchOneSource(src);
      const decision = decideStatus(parsed, nowMs);
      if (decision) {
        return {
          ok: true,
          oldStatus: book.status,
          newStatus: decision.status,
          reason: decision.reason,
          platform: parsed.viaApi ? src.platform + '(接口)' : parsed.viaJina ? src.platform + '+jina' : src.platform,
          url: src.url,
          lastDate: parsed.lastDateStr || (parsed.isCompleted ? '(完结无需日期)' : ''),
          schedule: parsed.scheduleLabel,
          coverUrl: parsed.coverUrl || '',
        };
      }
      errs.push(`${src.platform}: 状态已解析但缺少正篇日期，跳过此源`);
    } catch (e) {
      errs.push(`${src.platform}: ${String(e && e.message || e).slice(0, 120)}`);
    }
    await sleep(400);
  }
  return { ok: false, oldStatus: book.status, error: errs.join(' | ') };
}

// 与 sync.mjs 完全一致的序列化方式
function serializeBooksJs(publicBooks) {
  const json = JSON.stringify(publicBooks)
    .replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
  return 'window.__BOOKS__ = ' + json + ';\n';
}

export async function main() {
  if (!existsSync(BASE_PATH)) throw new Error('找不到 books.json');
  const books = JSON.parse(readFileSync(BASE_PATH, 'utf8'));
  const nowMs = Date.now();
  const today = normDate(nowMs);

  // 状态只会单向变（连载→停更/完结），所以不用每本每天都查。每天真正要抓的只有三类：
  // ① 没查过 / 抓取失败的（没有 last_ep，最不了解的先查）；② 快到停更阈值的（last_ep 距今 ≥13 天）；
  // ③ 停更书（要发现复更）。完结是终态不查；13 天内更新过的连载不可能刚过 14/30 天阈值，也不查。
  // 书库涨到几千上万本时，涨的是完结存量，这个「要查集」几乎不涨——这才是可扩展的关键
  //
  // 封面（零请求）：Ridi 的图床地址就是 img.ridicdn.net/cover/{书号}/large —— 书号在手直接拼出来，
  // 榜单 / 详情接口里的封面都验证过是这个规律。带 Ridi 链接又没封面的书在这里直接补，不花任何请求
  let nCover = 0;
  const ridiIdOf = b => {
    for (const u of [b.url].concat(b.urls || [])) {
      const m = /ridibooks\.com\/(?:library\/)?books\/(\d+)/.exec(String(u || ''));
      if (m) return m[1];
    }
    return '';
  };
  books.forEach(b => {
    if (b.cover_url) return;
    const r = ridiIdOf(b);
    if (r) { b.cover_url = `https://img.ridicdn.net/cover/${r}/large`; nCover++; }
  });

  // 封面补扫（有请求，只给 Ridi 拼不出封面的书）：完结 / 13 天内更新过的书状态不用查，
  // 但没封面的要补 —— 每天抽一小批，从它自己平台的返回里拿，全库补完一轮后这项自动归零
  const FRESH_SKIP_MS = 13 * 86400000;
  const SWEEP_CAP = 80;
  const toCheck = [], fresh = [], terminal = [];
  const lastEpMs = b => { const ms = parseDateKST(b.last_ep); return ms == null ? 0 : ms; };
  books.forEach((b, i) => {
    if (b.status === '完结') terminal.push(i);
    else if (b.status === '连载' && lastEpMs(b) && nowMs - lastEpMs(b) < FRESH_SKIP_MS) fresh.push(i);
    else toCheck.push(i);
  });
  toCheck.sort((a, b) => lastEpMs(books[a]) - lastEpMs(books[b]));   // 最旧 / 最不了解的排前面
  const needCover = terminal.filter(pos => !books[pos].cover_url).concat(fresh.filter(pos => !books[pos].cover_url));
  const sweepPart = needCover.slice(0, SWEEP_CAP);
  const restTerminal = terminal.filter(pos => !sweepPart.includes(pos));
  const restFresh = fresh.filter(pos => !sweepPart.includes(pos));
  const plan = toCheck.concat(sweepPart);
  const sweepSet = new Set(sweepPart);
  console.log(`开始检查 ${books.length} 本：状态要查 ${toCheck.length} 本（没查过 / 快到阈值 / 停更），`
    + `完结 ${terminal.length} 本 + 13 天内更新过 ${fresh.length} 本不查状态（其中没封面的 ${needCover.length} 本今天顺带补 ${sweepPart.length} 本）；`
    + `规则：官方完结→完结；官方休载→停更；有固定周期 ${THRESHOLD_FIXED_DAYS} 天无正篇→停更；无固定周期 ${THRESHOLD_IRREGULAR_DAYS} 天无正篇→停更`);

  // 并发 3 本一批，温和抓取；带总时间预算，到点就停（没查的保持原状态），别被 job 的上限整个掐掉、什么都没写回
  const results = new Array(books.length);
  const CONCURRENCY = 3;
  const startedAt = Date.now();
  let notChecked = 0;
  for (let i = 0; i < plan.length; i += CONCURRENCY) {
    if (Date.now() - startedAt > TIME_BUDGET_MINUTES * 60000) {
      notChecked = plan.length - i;
      for (let k = i; k < plan.length; k++) { const pos = plan[k]; results[pos] = { ok: false, oldStatus: books[pos].status, error: `本轮已用满 ${TIME_BUDGET_MINUTES} 分钟，没轮到查` }; }
      break;
    }
    const slice = plan.slice(i, i + CONCURRENCY);
    const settled = await Promise.allSettled(slice.map(pos => evaluateBook(books[pos], nowMs)));
    settled.forEach((s, idx) => {
      const pos = slice[idx];
      results[pos] = s.status === 'fulfilled' ? s.value : { ok: false, oldStatus: books[pos].status, error: String(s.reason && s.reason.message || s.reason) };
    });
    await sleep(800);
    // 每 30 本报一次进度：万一中途被掐，日志里也看得出卡在哪
    if ((i + CONCURRENCY) % 30 < CONCURRENCY || i + CONCURRENCY >= plan.length) {
      console.log(`  …已查 ${Math.min(i + CONCURRENCY, plan.length)}/${plan.length} 本（${Math.round((Date.now() - startedAt) / 1000)} 秒）`);
    }
  }
  restTerminal.forEach(pos => { results[pos] = { ok: true, terminal: true, oldStatus: books[pos].status, newStatus: books[pos].status }; });
  restFresh.forEach(pos => { results[pos] = { ok: true, fresh: true, oldStatus: books[pos].status, newStatus: books[pos].status }; });
  if (notChecked) console.log(`  ! 已用满 ${TIME_BUDGET_MINUTES} 分钟，后面 ${notChecked} 本这次没查（状态保持不变，明天会再查，越旧的越先查）`);
  console.log(`  Ridi 来源：作品页直连成功 ${ridiStats.page} 本，接口兜底成功 ${ridiStats.api} 本（失败 ${ridiStats.apiFails} 次${ridiStats.apiFails >= API_FUSE_LIMIT ? '，已熔断' : ''}），jina 镜像成功 ${ridiStats.jina} 本（失败 ${ridiStats.jinaFails} 次）`);

  const changed = [];
  const unchanged = [];
  const failed = [];
  let sweepFailed = 0;

  books.forEach((b, i) => {
    const r = results[i];
    if (r.terminal || r.fresh) return;   // 完结 / 最近更新过：状态不可能变，汇总里带一句就行，不逐本刷屏
    // 查到了最后正篇日期就记到书上（books.json 的 last_ep 字段），明天的「要查集」靠它算
    if (r.ok && /^\d{4}-\d{2}-\d{2}$/.test(r.lastDate || '')) b.last_ep = r.lastDate;
    // 封面直链同样顺手记（extractCover 已经过了域名白名单）；这本书今天没查到封面就不动旧的
    if (r.ok && r.coverUrl && b.cover_url !== r.coverUrl) { b.cover_url = r.coverUrl; nCover++; }
    // 补扫的书：只为拿封面，状态本来就锁定，逐本刷屏没意义，汇总里给个数
    if (sweepSet.has(i)) { if (!r.ok) sweepFailed++; return; }
    if (!r.ok) {
      failed.push({ book: b, r });
      console.log(`  [保留原状态] ${b.id} ${b.title_zh || b.title_ko}：当前=${b.status}（抓取失败: ${r.error}）`);
      return;
    }
    if (r.newStatus !== b.status) {
      b.status = r.newStatus;
      b.updated_at = today;
      changed.push({ b, r });
      console.log(`  [变更] ${b.id} 《${b.title_zh || b.title_ko}》 ${r.oldStatus} -> ${r.newStatus} | 来源 ${r.platform} | 最后正篇 ${r.lastDate || '-'} | 依据: ${r.reason}`);
    } else {
      unchanged.push({ b, r });
      console.log(`  [不变] ${b.id} 《${b.title_zh || b.title_ko}》 ${b.status} | 来源 ${r.platform} | 最后正篇 ${r.lastDate || '-'} | ${r.reason}`);
    }
  });

  console.log(`\n汇总：变更 ${changed.length} 本，保持不变 ${unchanged.length} 本，完结（终态未查）${restTerminal.length} 本，最近更新过（不可能停更，未查）${restFresh.length} 本，`
    + `封面新增 ${nCover} 本（Ridi 拼链接 + 补扫），补扫失败 ${sweepFailed} 本，抓取失败保留原状态 ${failed.length} 本。`);

  // 如果要查的书一本都没成功解析（大概率平台封了 runner IP 或网络故障），退出码 1 报警，且不写文件
  if (changed.length + unchanged.length + nCover === 0 && plan.length > 0) {
    console.error('本次没有任何一本书成功获取状态或封面，已中止且不修改文件。');
    process.exitCode = 1;
    return;
  }

  if (isDryRun()) {
    console.log('DRY RUN 模式：未写入任何文件。');
    return;
  }

  if (changed.length > 0 || nCover > 0) {
    const publicBooks = books.map(b => {
      if (b.verified !== '已核实') return b;
      const { url: _u, urls: _us, ...rest } = b;
      return { ...rest, url: '', urls: [] };
    });
    writeFileSync(BASE_PATH, JSON.stringify(books, null, 2) + '\n', 'utf8');
    writeFileSync(JS_PATH, serializeBooksJs(publicBooks), 'utf8');
    console.log('已写入 books.json 和 books.js');
  } else {
    console.log('状态无变化，不写文件（避免无意义提交）');
  }
}

// 入口判断：两边都取真实路径再比。原来的 import.meta.url === pathToFileURL(argv[1]) 在 Windows 目录联接 / 映射盘 /
// 短文件名下会不相等（Node 把模块解析成了真实路径）→ main() 静默不执行，退出码还是 0
function isMain() {
  try {
    if (!process.argv[1]) return false;
    const real = p => {
      const r = process.platform === 'win32' ? realpathSync.native(p) : realpathSync(p);
      return process.platform === 'win32' ? r.toLowerCase() : r;
    };
    return real(process.argv[1]) === real(fileURLToPath(import.meta.url));
  } catch { return false; }
}
if (isMain()) {
  main().catch(e => {
    console.error(e);
    process.exit(1);
  });
}
