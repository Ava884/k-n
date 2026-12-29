#!/usr/bin/env node
// 选书纯规则粗筛引擎（零模型调用、零积分）
// 规则来源：《筛选章程_v1.md》（2026-12-27 按用户回答定稿）
// 用法：
//   node filter_rules.mjs --input candidates.json --out result.json
//   node filter_rules.mjs --selftest
//
// 输入 candidates.json 每个元素（字段缺省均可）：
//   { title_ko, title_zh, category, tags:[], description, reviews:[{text, likes, rating}] }
// 输出：每本给出 verdict（优先收 / 收 / 待定 / 剔除）、tier、code、reasons、evidence。

import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

export const RULES_VERSION = 'v1.6';   // v1.6：跨平台评论参与 CP/文笔 扫描 + 跨平台评分（Naver / KakaoPage）折算后计入口碑池（每平台封顶）

// ---------- 0. 官方分类闸门 ----------
const ROMANCE_CATEGORY = /로맨스|로판|BL(?![a-zA-Z])|GL(?![a-zA-Z])|백합|오메가버스|言情|耽美|纯爱/i;

// ---------- 1. CP / 关系 规则 ----------
// 明确「无 CP」的肯定句（命中后该句不再当雷）
const NCP_POS = /노맨스|노엔페어|노커플|무\s*CP|비연애|연애(?:선|요소|씬)?\s*(?:가|는|도|를)?\s*(?:전혀|거의|아예)?\s*(?:없|안|제로|0)|로맨스(?:선|요소)?\s*(?:가|는|도|를)?\s*(?:전혀|거의|아예)?\s*(?:없|안|제로|0)|여주(?:가|는|도|를)?\s*(?:아예|전혀|거의)?\s*(?:없|안)|여캐(?:가|는)?\s*(?:없|안)|히로인(?:이|가|은)?\s*(?:없|안)|여자\s*친구(?:가|는)?\s*(?:없|안)|공식\s*커플\s*(?:은|이|도)?\s*없|커플\s*(?:은|이|도)?\s*없|썸\s*(?:도)?\s*없|후궁\s*(?:이|은|도)?\s*없|하렘\s*(?:이|은|도)?\s*없|无\s*CP|無\s*CP|无cp|没有\s*CP|无女主|無女主|没有女主|无恋爱|无官配|没有恋爱|没有官配|无后宫|没有后宫|恋爱线为?零|不谈恋爱|不婚|无感情线|女主苗头全无/i;

// 读者「希望/催更」恋爱线：不是雷，直接忽略
const META_HOPE = /(?:독자|댓글|리뷰)[^.!?\n]{0,20}(?:결혼|연애|로맨스|커플|CP|바라|원하|기대)|(?:결혼|연애|로맨스)[^.!?\n]{0,10}(?:바라|원하|기대)|希望[^。！？\n]{0,12}(?:结婚|恋爱|感情线|CP)|想看[^。！？\n]{0,8}(?:恋爱|感情线|CP)|求[^。！？\n]{0,6}(?:恋爱|感情线)/i;

// D 档：实锤官配 / 交往 / 结婚 / 后宫
const REJECT_HARD = /여주(?:가|는|와|랑|하고|의)?\s*(?:생|있|나타|등장|결혼)|히로인(?:이|가)?\s*(?:생|있|등장)|여자\s*친구|여친|아내|부인|마누라|결혼(?:했|함|하|식|을)|기혼|유부남|후궁|하렘|첩\s*(?:을|이|에게)|연애(?:를|했|함|하|중)|사귀(?:다|었|는|기)|고백(?:을|했|받)|키스|임신|출산|정략혼|약혼|신부|가정을\s*꾸|애인|연인|부부|재혼|장가|시집|女主(?:角)?(?:出现|登场|成|是)|老婆|妻子|结婚|成亲|后宫|恋爱|交往|告白|亲吻|怀孕|未婚妻|新娘/i;

// C 档：女配/女主单恋、倒贴、主动暧昧（用户：「女的倒贴不行」）
const FEMALE_THROW = /(?:여캐|여주|여자|여성|미녀|공녀|아가씨|히로인)[^.!?\n]{0,14}(?:대시|꼬시|짝사랑|첫사랑|반하|홀딱|먼저\s*(?:고백|다가|키스|스킨십)|좋아(?:한|해)|집착|유혹|선수)|(?:女配|女角|女主|女生|女性|女角色|女人|公主|千金)[^。！？\n]{0,14}(?:倒贴|单恋|暗恋|明恋|迷恋|花痴|主动|撩|勾引|投怀|喜欢上)/i;

// S 档：男配暧昧倒贴 / 兄弟情羁绊（用户偏好加分）
const MALE_BRO = /브로맨스|비엘|BL\s*(?:느낌|향|성|물|커플|감|판|같|스러)|남캐(?:들|가|끼리)?[^.!?\n]{0,14}(?:끼리|케미|집착|좋아|대시|꼬시|아낌|챙김|사랑|버디|형아|형님)|남자\s*끼리|남자들\s*끼리|남주들|형아|형님|동료\s*(?:애|케미)|케미|우정|兄弟情|男男|卖腐|腐女|双男主|好磕|磕|嗑|cp感|CP感|男一男二/i;

// B 档：大乱炖（用户：「都大乱炖了那就随意了」）
const BIG_MIX = /대환장|난장판|올\s*(?:커플|CP)|다양한\s*(?:CP|커플|조합)|커플링|아무나랑|잡혼|대혼돈|大乱炖|乱炖|全员\s*CP|各种\s*CP|什么\s*CP|多\s*CP|都能磕|哪对都能|嗑哪对|磕哪对/i;

// 亡妻 / 鳏夫 / 离异
const WIDOWER = /아내(?:가|를|와|랑|의)?\s*(?:죽|먼저|잃)|사별|홀아비|이혼|전처|미망인|아내\s*없|亡妻|丧妻|鳏夫|寡夫|离婚|前妻|去世的妻子|亡故的妻子|妻子去世|妻子死后|丧偶/i;
const LONGING = /그리움|그리워|그리운|추억|잊지\s*못|못\s*잊|환영|꿈에\s*나|怀念|思念|追忆|回忆|忘不了|梦里|梦中/i;

// ---------- 2. 题材规则（原因 B：看叙事重心是不是「人」） ----------
const MECH = /회귀|빙의|환생|전생|시스템|상태창|스킬|게이트|헌터|던전|각성|퀘스트|미션|컨셉|계약|알바|취업|면접|재벌\s*3세|아이돌|배우|감독|매니저|게임|플레이어|로그인|세계관|회빙환|타임슬립|타임리프|육아|힐링|코미디|개그|穿越|重生|穿书|系统|任务|异能|怪谈|规则怪谈|直播|综艺|偶像|演员|导演|育儿|治愈|搞笑/gi;

const MACRO_STRONG = /정벌|정복|건국|개국|창업|군벌|제국|식민지|식민|반란|쿠데타|혁명|정권|영토|전쟁|외교|조약|만주|대지주|대원수|총독|삼국지|독립운동|패권|군사|병법|전술|전략|용병|총기|아프리카|문명|산업|무역|개간|농장|황제|왕조|황실|개혁|军阀|政变|叛军|帝国|征服|开荒|殖民|建国|开国|战争|外交|领土|政权|改革|军政|地缘|霸权/gi;
const MACRO_WEAK = /조선|고려|무관|벼슬|관료|궁정|백성|민생|세금|국가|나라|정치|천하|대륙|상단|미국|중국|일본|러시아|소련|유럽|朝鲜|朝廷|皇帝|王朝|领主|时代|历史/gi;

const MICRO = /동료|친구|가족|형제|스승|제자|동생|형아|형님|오빠|누나|언니|육아|아이|파티|길드|팀|관계|케미|성장|치유|힐링|복수|미스터리|추리|일상|코믹|개그|동료애|우정|보호|지킨|함께|곁에|同伴|朋友|家人|兄弟|师徒|伙伴|羁绊|成长|治愈|日常|守护|救赎|保护|陪伴|搞笑/gi;

function uniqMatches(re, text) {
  const out = new Set();
  for (const m of String(text || '').matchAll(re)) out.add(m[0].toLowerCase());
  return out;
}

function likeWeight(r) {
  const l = Number(r?.likes ?? r?.like_count ?? 0);
  return l >= 30 ? 3 : l >= 8 ? 2 : 1;
}

function splitSentences(text) {
  return String(text || '').split(/[.!?。！？\n]+/).map(s => s.trim()).filter(Boolean);
}

function pushHit(bucket, snippet, likes, tag) {
  if (bucket.length < 5) bucket.push(`[${tag ? tag + '·' : ''}赞${likes || 0}] ${snippet.slice(0, 90)}`);
}

// 跨平台评论（KakaoPage / Naver Series，screen.py 的 platform_reviews）→ 统一的文档列表
// 结构：platform_reviews = { kakao: { like:[...], latest:[...], total }, naver: { newest:[...], total } }
// 每条评论 { text, likes, uid, ... }；like 与 latest 里可能是同一批评论 → 按平台 + uid 去重，避免重复计权重
function platformReviewDocs(cand) {
  const out = [];
  const pr = cand && cand.platform_reviews;
  if (!pr || typeof pr !== 'object') return out;
  for (const [pk, lab, keys] of [['kakao', 'Kakao', ['like', 'latest']], ['naver', 'Naver', ['newest']]]) {
    const d = pr[pk];
    if (!d || typeof d !== 'object') continue;
    const seen = new Set();
    for (const key of keys) {
      for (const r of (d[key] || [])) {
        if (!r || typeof r !== 'object') continue;
        const text = String(r.text || '').trim();
        if (!text) continue;
        const uid = r.uid != null ? String(r.uid) : (text.slice(0, 40) + '|' + (r.likes || 0));
        if (seen.has(uid)) continue;
        seen.add(uid);
        out.push({ text, likes: Number(r.likes ?? r.like_count ?? 0), rating: null, src: 'platform', tag: lab });
      }
    }
  }
  return out;
}

export function scan(cand) {
  const s = { pos: 0, hard: 0, fThrow: 0, mbro: 0, bigMix: 0, widow: 0, longing: 0, hits: {} };
  const docs = [];
  for (const r of (cand.reviews || [])) {
    if (r && typeof r === 'object') docs.push({ text: r.text || r.content || '', likes: Number(r.likes ?? r.like_count ?? 0), src: 'review' });
  }
  for (const r of platformReviewDocs(cand)) docs.push({ text: r.text, likes: r.likes, src: 'platform', tag: r.tag });
  if (cand.description) docs.push({ text: cand.description, likes: 0, src: 'desc' });

  for (const d of docs) {
    const w = d.src === 'desc' ? 1 : likeWeight(d);
    const text = d.text;
    if (!text.trim()) continue;
    const hl = d.src === 'desc' ? '简介' : d.likes;
    const ht = d.tag || '';

    if (MALE_BRO.test(text)) { s.mbro += w; pushHit(s.hits.mbro ||= [], text, hl, ht); }
    if (BIG_MIX.test(text)) { s.bigMix += w; pushHit(s.hits.bigMix ||= [], text, hl, ht); }

    for (const sent of splitSentences(text)) {
      if (NCP_POS.test(sent)) { s.pos += w; pushHit(s.hits.pos ||= [], sent, hl, ht); continue; }
      if (META_HOPE.test(sent)) continue;
      if (WIDOWER.test(sent)) {
        s.widow += w;
        if (LONGING.test(sent)) s.longing += w;
        pushHit(s.hits.widow ||= [], sent, hl, ht);
        continue;
      }
      if (REJECT_HARD.test(sent)) { s.hard += w; pushHit(s.hits.hard ||= [], sent, hl, ht); continue; }
      if (FEMALE_THROW.test(sent)) { s.fThrow += w; pushHit(s.hits.fThrow ||= [], sent, hl, ht); continue; }
      if (LONGING.test(sent)) { s.longing += w; pushHit(s.hits.longing ||= [], sent, hl, ht); }
    }
  }
  return s;
}

export function narrative(cand) {
  const text = [cand.title_ko, cand.title_zh, cand.description].filter(Boolean).join(' ');
  const mech = uniqMatches(MECH, text).size;
  const strong = uniqMatches(MACRO_STRONG, text).size;
  const weak = uniqMatches(MACRO_WEAK, text).size;
  const micro = uniqMatches(MICRO, text).size;
  const macro = strong * 2 + weak;
  // 原因 B：宏观军政/地缘信号强且压过人物信号 → 待定（看简介）
  const flag = (macro >= 4 && macro > micro) || (macro >= 2 && micro === 0 && mech === 0);
  return { mech, strong, weak, micro, macro, flag };
}

// ---------- 3. 质量口碑闸门 v1.6（版本隔离 + 跨平台评分计入(封顶) + 老书重出不因分淘汰 + 贝叶斯摊薄 + 80/200） ----------
// 2026-12-29 按用户要求「口碑也参考其它平台」：
//   · 同平台不同版本（同一 platform 不同 edition）仍不混算，只作参考（版本隔离不变）；
//   · 跨平台评分（Naver Series / KakaoPage，多为 10 分制）折算成 5 分制后计入同一个评分池，
//     但每个平台权重封顶 crossMaxWeight（默认 40；Naver 未公开人数按封顶算），避免虚高的 9.9/10 淹没 Ridi；
//   · 其它规则不变：老书重出 / 修订版 / 套装分数再低也不淘汰；< 80 人早期观察；80~199 只待定复评；
//     ≥ 200 人且摊薄修正分 < 4.25 或 1~2 星占比 > 8% 才允许「剔除·低分」；1~2 星占比只用 Ridi 分布。
//   · 贝叶斯摊薄：修正分 = (n × 主版本均分 + 60 × 4.6) ÷ (n + 60)，人越少越向站内均值 4.6 靠。
export const QUALITY_TH = {
  weakBelow: 80,       // 主版本评分人数 < 80：不看得分（仅看差评文本），内部标「早期观察」
  strongAt: 200,       // 主版本评分人数 ≥ 200 才允许「剔除·低分」
  prior: 4.6,          // 站内口碑先验均分（5 分制）
  priorN: 60,          // 先验强度（相当于 60 个评分）
  rejectShrunk: 4.25,  // 修正分 < 4.25 → 差评档
  warnShrunk: 4.45,    // 4.25~4.45 → 待定/一般
  rejectLowShare: 8,   // 1~2 星占比 > 8% → 差评档
  warnLowShare: 5,     // 5%~8% → 待定/一般
  naverMaxWeight: 30,  // Naver 当主平台（无 Ridi 链接）时的虚拟权重上限（没公开评分人数 + 分数虚高）
  crossMaxWeight: 40,  // 跨平台评分每个平台计入的权重上限（折算到 5 分制后；Naver 没公开人数则按上限算）
};

// 老书重出 / 修订版 / 套装信号（命中即 old_reissue：不因评分淘汰）
export const OLD_REISSUE_RE = /개정판|재출간|복간|구작|완결작|구판|합본|\d+\s*권\s*세트|전\s*\d+\s*권|修订版|重出|再版|套装/i;

export function detectOldReissue(cand) {
  if (typeof cand.old_reissue === 'boolean') return cand.old_reissue;
  const text = [cand.title_ko, cand.title_zh, cand.description, cand.edition, cand.publish_note].filter(Boolean).join(' ');
  if (OLD_REISSUE_RE.test(text)) return true;
  const y = Number(String(cand.publish_date || '').slice(0, 4));
  if (y && y <= new Date().getFullYear() - 6) return true;
  return false;
}

// 按版本记账：主版本（同 platform + 同 edition）全额计入；同平台其它 edition 只作参考（版本隔离）；
// 其它平台（naver / kakao 等）折算 5 分制后按 crossMaxWeight 封顶计入
export function poolRatings(ratings, opts = {}) {
  const list = (ratings || []).filter(rt => rt && rt.avg != null);
  if (!list.length) return { n: 0, pooledAvg5: null, shrunk: null, lowShare: null, parts: [], references: [], crossEff: 0, primary: null };
  let primary = list.find(rt => rt.primary === true);
  if (!primary && opts.primaryPlatform) primary = list.find(rt => rt.platform === opts.primaryPlatform);
  if (!primary) primary = list.find(rt => rt.platform === 'ridi') || list[0];
  const keyOf = (rt) => `${rt.platform || ''}::${rt.edition || ''}`;
  const inPool = list.filter(rt => keyOf(rt) === keyOf(primary));
  const others = list.filter(rt => !inPool.includes(rt));
  const references = others.filter(rt => (rt.platform || '') === (primary.platform || ''));   // 同平台不同版本 → 只参考
  const cross = others.filter(rt => (rt.platform || '') !== (primary.platform || ''));      // 其它平台 → 封顶计入

  let n = 0; let sum = 0; let distLow = 0; let distTotal = 0; let crossEff = 0;
  const parts = [];
  for (const rt of inPool) {
    const scale = Number(rt.scale || 5) || 5;
    const avg5 = Number(rt.avg) / scale * 5;
    let eff = Number(rt.count || rt.ratingCount || 0);
    if (rt.platform === 'naver') eff = Math.min(eff || QUALITY_TH.naverMaxWeight, QUALITY_TH.naverMaxWeight);
    if (!(eff > 0)) continue;
    n += eff; sum += avg5 * eff;
    parts.push({ platform: rt.platform || '', avg5: Number(avg5.toFixed(2)), eff });
    const dist = Array.isArray(rt.dist) && rt.dist.length === 5 ? rt.dist : null;
    if (dist) { distLow += dist[0] + dist[1]; distTotal += dist.reduce((a, b) => a + b, 0); }
  }
  for (const rt of cross) {
    const scale = Number(rt.scale || 5) || 5;
    const avg5 = Number(rt.avg) / scale * 5;
    let eff = Number(rt.count || rt.ratingCount || 0);
    eff = Math.min(eff > 0 ? eff : QUALITY_TH.crossMaxWeight, QUALITY_TH.crossMaxWeight);   // 每平台封顶
    if (!(eff > 0)) continue;
    n += eff; sum += avg5 * eff; crossEff += eff;
    parts.push({ platform: rt.platform || '', avg5: Number(avg5.toFixed(2)), eff, cross: true });
  }
  const refs = references.map(rt => ({
    platform: rt.platform || '', avg: Number(rt.avg), scale: Number(rt.scale || 5) || 5,
    count: Number(rt.count || 0) || null, edition: rt.edition || '',
  }));
  const primaryInfo = { platform: primary.platform || '', edition: primary.edition || '' };
  if (n === 0) return { n: 0, pooledAvg5: null, shrunk: null, lowShare: null, parts: [], references: refs, crossEff: 0, primary: primaryInfo };
  const pooledAvg5 = sum / n;
  const shrunk = (pooledAvg5 * n + QUALITY_TH.prior * QUALITY_TH.priorN) / (n + QUALITY_TH.priorN);
  return {
    n,
    pooledAvg5: Number(pooledAvg5.toFixed(2)),
    shrunk: Number(shrunk.toFixed(2)),
    lowShare: distTotal ? Number((distLow / distTotal * 100).toFixed(1)) : null,
    parts, references: refs, crossEff, primary: primaryInfo,
  };
}

// 文笔类差评（用户：文笔不好 → 不收）
const WRITING_BAD = /문체|글발|필력|문장력|필체|어색|유치|중2병|발연기|급발진|번역투|오글|글솜씨|작가\s*(?:가|님|의)?\s*글|글이\s*(?:안|별로|딱딱|매끄럽지)|筆力|笔力|文笔|文風|文风|写得(?:很|太)?(?:差|烂|白|水)|拉胯|小学生文笔|流水账|干瘪/i;
// 套路 / 结构类差评（只提示待定，不单独否决——판소 读者本来就吃套路）
const CLICHE_BAD = /클리셰|뻔하|뻔한|식상|전형적|용두사미|급마무리|개연성|설정\s*구멍|산으로|지루|노잼|재미없|하차|드랍|망작|돈아깝|套路|老套|俗套|烂尾|水字数|注水|无脑|降智|无聊|弃了|看不下去|强行|崩了/i;
// 更新问题类（휴재/断更/伪完结…只记「更新问题」，不算文笔/套路雷）
const UPDATE_ISSUE = /휴재|연재\s*(?:지연|밀림|중단|중지)|등록\s*(?:밀림|지연|중단)|업로드\s*(?:밀림|지연)|작가\s*(?:태도|잠수)|잠수|무기한|완결\s*났는데|伪完结|断更|停更|休载|请假|更新太慢|更新慢/i;
// 同一句里出现真心夸奖 → 不算差评（防「뻔한데 재밌다」「클리셰지만 꿀잼」误杀）
const PRAISE_GUARD = /재밌|재미있|꿀잼|최고|추천|명작|인생작|감동|좋았|좋아요|좋다|잼있|好看|真香|上头|推荐|喜欢|神作/i;

export function assessQuality(cand) {
  const notes = [];
  const reasons = [];
  const ratings = Array.isArray(cand.ratings) ? cand.ratings : (cand.rating ? [cand.rating] : []);
  const oldReissue = detectOldReissue(cand);
  const pool = poolRatings(ratings, { primaryPlatform: cand.primary_platform });
  const signals = { n: pool.n, pooledAvg5: pool.pooledAvg5, shrunk: pool.shrunk, lowShare: pool.lowShare, parts: pool.parts, references: pool.references, crossEff: pool.crossEff, primary: pool.primary, old_reissue: oldReissue };
  const crossParts = (pool.parts || []).filter(p => p.cross);
  let level = 'unknown'; // unknown < ok < watch < warn < bad
  let code = 'Q-数据不足';
  const RANK = { unknown: 0, ok: 1, watch: 2, warn: 3, bad: 4 };
  const setWorst = (lvl, c, r) => {
    if (RANK[lvl] > RANK[level] && lvl !== 'unknown') { level = lvl; code = c; }
    if (r) reasons.push(r);
  };

  // 3.0 版本隔离 + 跨平台折算提示
  if (pool.references.length) {
    notes.push('同平台其它版本评分只作参考、不计入人数门槛：' + pool.references.map(x => `${x.platform}${x.edition ? '(' + x.edition + ')' : ''} ${x.avg}/${x.scale}`).join('、'));
  }
  if (crossParts.length) {
    notes.push(`跨平台评分折算 5 分制后计入（每平台封顶 ${QUALITY_TH.crossMaxWeight} 人）：`
      + crossParts.map(p => `${p.platform} ${p.avg5}/5≈${p.eff}人`).join('、'));
  }
  if (oldReissue) notes.push('老书重出/修订版/套装（old_reissue）：评分再低也不淘汰，只内部观察；淘汰要看差评文本或人工审核');

  // 3.1 评分（主版本 + 跨平台折算 → 贝叶斯摊薄 → 按证据强度分档）
  if (pool.n === 0) {
    notes.push('未取到评分数据：只按 CP / 题材 / 差评文本判断');
  } else {
    const desc = `评分 ${pool.n} 人${crossParts.length ? `（含跨平台折算 ${pool.crossEff} 人）` : ''}、均分 ${pool.pooledAvg5}/5、摊薄修正后 ${pool.shrunk}/5`
      + (pool.lowShare != null ? `、1~2 星占比 ${pool.lowShare}%` : '');
    const lowBad = pool.lowShare != null && pool.lowShare > QUALITY_TH.rejectLowShare;
    const lowWarn = pool.lowShare != null && pool.lowShare >= QUALITY_TH.warnLowShare;
    let lvl = 'ok'; let c = 'Q-口碑良好'; let r = `评分良好（${desc}）`;

    if (pool.n < QUALITY_TH.weakBelow) {
      lvl = 'watch'; c = 'Q-早期观察';
      r = `样本不足 ${QUALITY_TH.weakBelow} 人（实际 ${pool.n} 人）：不据此判低分，只内部标记「早期观察」，人数到 ${QUALITY_TH.weakBelow} 自动复评（${desc}）`;
    } else if (pool.n < QUALITY_TH.strongAt) {
      if (pool.shrunk < QUALITY_TH.rejectShrunk || lowBad) {
        lvl = 'warn'; c = 'Q-待定复评';
        r = `评分 ${pool.n} 人，未到「可淘汰」的 ${QUALITY_TH.strongAt} 人门槛，只进待定复评（${desc}）`;
      } else if (pool.shrunk < QUALITY_TH.warnShrunk || lowWarn) {
        lvl = 'warn'; c = 'Q-口碑一般'; r = `评分中下，建议看简介/试读（${desc}）`;
      }
    } else {
      if (pool.shrunk < QUALITY_TH.rejectShrunk || lowBad) {
        lvl = 'bad'; c = 'Q-低分';
        r = `证据充分且口碑差（≥${QUALITY_TH.strongAt} 人）：${desc}`;
      } else if (pool.shrunk < QUALITY_TH.warnShrunk || lowWarn) {
        lvl = 'warn'; c = 'Q-口碑一般'; r = `评分中下（${desc}）`;
      }
    }
    // 老书重出：分数低也不淘汰，降级为内部观察
    if (oldReissue && (lvl === 'bad' || lvl === 'warn')) {
      lvl = 'watch'; c = 'Q-老书观察';
      r = `老书重出/修订版/套装（${desc}）：不因评分淘汰，只内部观察，淘汰看差评文本或人工审核`;
    }
    setWorst(lvl, c, r);
  }

  // 3.2 低分差评文本（只看给了低分的评论；没打分字段的评论须有明确文笔差评词才计入）
  const writing = []; const cliche = []; const updates = [];
  let wScore = 0; let cScore = 0;
  const allRevs = [];
  for (const r of (cand.reviews || [])) { if (r && typeof r === 'object') allRevs.push({ r, tag: '' }); }
  for (const r of platformReviewDocs(cand)) allRevs.push({ r, tag: r.tag });
  for (const { r, tag } of allRevs) {
    const text = String(r.text || r.content || '').trim();
    const rating = r.rating == null ? null : Number(r.rating);
    if (!text) continue;
    const likes = Number(r.likes ?? r.like_count ?? 0);
    const lowStar = rating != null ? rating <= 2 : false;
    const pre = `${tag ? tag + '·' : ''}${rating == null ? '无分' : rating + '星'}·赞${likes}`;
    for (const sent of splitSentences(text)) {
      if (PRAISE_GUARD.test(sent)) continue;
      const w = WRITING_BAD.test(sent);
      if (!w && UPDATE_ISSUE.test(sent)) {
        if (updates.length < 4) updates.push(`[${pre}] ${sent.slice(0, 80)}`);
        continue; // 更新问题不记文笔/套路雷
      }
      const c = CLICHE_BAD.test(sent);
      if (!w && !c) continue;
      const weight = (lowStar ? 2 : (rating == null ? 1 : 0)) + (likes >= 20 ? 2 : likes >= 5 ? 1 : 0);
      if (weight <= 0) continue;
      const item = `[${pre}] ${sent.slice(0, 80)}`;
      if (w) { wScore += weight + 1; if (writing.length < 4) writing.push(item); }
      else if (c) { cScore += weight; if (cliche.length < 4) cliche.push(item); }
    }
  }
  if (wScore >= 3 || writing.some(x => /赞(\d+)\]/.exec(x) && Number(RegExp.$1) >= 20)) {
    setWorst('bad', 'Q-文笔差评', `多条低分评论直指文笔/文风问题（权重 ${wScore}）——文本证据可越级，不看人数也不看是否老书`);
  } else if (wScore >= 1) {
    setWorst('warn', 'Q-文笔差评待核', `有零星评论说文笔不好（权重 ${wScore}），量少先待核`);
  }
  if (wScore < 3) {
    if (cScore >= 4) setWorst('warn', 'Q-套路/结构差评', `低分评论多提套路、烂尾、灌水、逻辑崩（权重 ${cScore}）——不自动否决，看简介/试读定`);
    else if (cScore >= 1 && cScore < 4) notes.push(`有少量套路/结构吐槽（权重 ${cScore}），不单独否决`);
  }
  if (updates.length) notes.push('有「更新问题」类差评（휴재/断更/更新慢），只记状态问题，不算文笔雷');

  return { level, code, reasons, signals, notes, writingHits: writing, clicheHits: cliche, updateHits: updates, old_reissue: oldReissue };
}

function make(cand, verdict, tier, code, reason, extra = {}) {
  return {
    title_ko: cand.title_ko || '',
    title_zh: cand.title_zh || '',
    category: cand.category || '',
    verdict, tier, code, reason,
    ...extra,
  };
}

function classifyCP(cand) {
  // 0. 官方言情分类闸门
  if (ROMANCE_CATEGORY.test(cand.category || '')) {
    return make(cand, '剔除', '官方言情分类', 'G-言情分类', `官方主分类含言情/BL：${cand.category}`);
  }

  const s = scan(cand);
  const ev = (o) => Object.fromEntries(Object.entries(s.hits).filter(([k]) => !o || o.includes(k)));

  // 1. 实锤官配
  if (s.hard >= 2 && s.pos === 0) {
    return make(cand, '剔除', '正文实锤官配/恋爱线', 'H-实锤官配', `评论区有实锤恋爱/婚姻/后宫句且无「无CP」反证（雷评权重 ${s.hard}）`, { evidence: ev(['hard']), scores: s });
  }
  if (s.hard >= 2 && s.pos > 0) {
    return make(cand, '待定', '评论证据互相冲突', 'H-证据冲突', `同时出现「无CP」（权重 ${s.pos}）和「有恋爱/婚姻」（权重 ${s.hard}）的评论，需看简介/原文`, { evidence: ev(['pos', 'hard']), scores: s });
  }
  // 2. 女配倒贴（用户：女的倒贴不行；但大乱炖随意）
  if (s.fThrow >= 2 && s.bigMix === 0) {
    return make(cand, '剔除', '女配单恋/倒贴', 'H-女配倒贴', `评论区明确提到女性角色单恋/倒贴/主动暧昧（权重 ${s.fThrow}）`, { evidence: ev(['fThrow']), scores: s });
  }
  // 3. 单一低权重雷评 → 待定
  if (s.hard === 1 && s.pos === 0) {
    return make(cand, '待定', '单一低赞雷评', 'H-单一雷评', '只有一条低权重评论提到恋爱/女主，无「无CP」反证，需看简介确认', { evidence: ev(['hard']), scores: s });
  }
  if (s.fThrow === 1 && s.bigMix === 0) {
    return make(cand, '待定', '单一女配倒贴线索', 'H-女配倒贴待核', '只有一条低权重评论提到女性角色倒贴/单恋，需确认是否全书贯穿', { evidence: ev(['fThrow']), scores: s });
  }
  // 4. 亡妻/离异（用户：有男配暧昧兄弟情 → 收；纯怀念无新关系 → 不收）
  if (s.widow > 0) {
    if (s.mbro > 0) {
      return make(cand, '收', '亡妻/离异·有男配兄弟情', 'W-有男配关系', '亡妻/离异设定，但评论/简介有男配暧昧倒贴或兄弟情发展', { evidence: ev(['widow', 'mbro']), scores: s });
    }
    if (s.longing > 0) {
      return make(cand, '剔除', '一直怀念亡妻/前任', 'H-怀念亡妻', '亡妻/离异设定且无男配关系线，评论/简介显示持续怀念', { evidence: ev(['widow', 'longing']), scores: s });
    }
    return make(cand, '待定', '亡妻/离异设定不明确', 'W-待核', '有亡妻/离异设定，但未判断出男配关系或怀念线，需看简介', { evidence: ev(['widow']), scores: s });
  }
  // 5. 题材：叙事重心（原因 B）
  const n = narrative(cand);
  if (n.flag) {
    return make(cand, '待定', '宏观军政/地缘叙事信号强', 'T-宏观军政', `简介/标题里建国、战争、外交、政权、领地等宏观词偏多（宏观分 ${n.macro} > 人物分 ${n.micro}，机制词 ${n.mech}），需读简介确认重心是否在「人」`, { evidence: ev(['pos', 'mbro', 'bigMix']), scores: s, narrative: n });
  }
  // 6. 正面放行
  if (s.bigMix > 0) {
    return make(cand, '收', '大乱炖·随意', 'B-随意收', '评论出现大乱炖/各种CP皆可磕、且无实锤官配 → 按「大乱炖随意」收', { evidence: ev(['pos', 'mbro', 'bigMix']), scores: s, narrative: n });
  }
  if (s.mbro > 0) {
    return make(cand, '优先收', '男配暧昧/兄弟情·好磕', 'S-优先收', '无实锤官配，且评论/简介有男配暧昧倒贴或兄弟情羁绊（你的偏好加分）', { evidence: ev(['pos', 'mbro']), scores: s, narrative: n });
  }
  return make(cand, '收', '未发现CP雷', 'A-干净收', '无实锤官配、无女配倒贴、叙事重心偏人物 → 自动通过', { evidence: ev(['pos']), scores: s, narrative: n });
}

// 最终结论 = CP/题材规则（cp_verdict） + 质量口碑闸门（quality）
export function classify(cand) {
  const cp = classifyCP(cand);
  const q = assessQuality(cand);
  const base = { cp_verdict: cp.verdict, quality: q };
  if (cp.verdict === '剔除') return { ...cp, ...base }; // 已剔除，质量只作附加信息
  if (q.level === 'bad') {
    return make(cand, '剔除', '质量口碑差', q.code,
      `CP/题材过关（${cp.verdict}·${cp.code}），但质量闸门不过：${q.reasons.join('；')}`,
      { ...base, evidence: cp.evidence, scores: cp.scores, tier_before: cp.tier });
  }
  if (q.level === 'warn' && (cp.verdict === '收' || cp.verdict === '优先收')) {
    return make(cand, '待定', '质量待核', q.code,
      `CP/题材为「${cp.verdict}·${cp.code}」，但质量存疑：${q.reasons.join('；')}（${q.notes.join('；')}）`,
      { ...base, evidence: cp.evidence, scores: cp.scores, tier_before: cp.tier });
  }
  return { ...cp, ...base };
}

// ---------- 自测（验收真题） ----------
export const SELFTEST_CASES = [
  {
    name: '我养育的S级（评论吵BL但无官配）',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '내가 키운 S급들', title_zh: '我养育的S级', category: '퓨전 판타지',
      description: '죽음에서 돌아온 주인공이 동생과 아이를 키우며 S급 각성자들을 키운다.',
      reviews: [
        { text: '주인공이 남자들한테만 관대하고 BL 느낌 난다', likes: 320 },
        { text: '근데 공식 커플은 없고 노맨스임. 그냥 형제애지', likes: 120 },
        { text: '여주가 없다는 게 너무 좋다', likes: 40 },
      ],
    },
  },
  {
    name: '伯爵家的混混',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '백작가의 망나니가 되었다', title_zh: '成为伯爵家的混混', category: '퓨전 판타지',
      description: '망나니가 되어 버린 몸으로 가문을 지킨다. 로맨스 없음.',
      reviews: [
        { text: '로맨스가 전혀 없다. 노맨스 확실', likes: 649 },
        { text: '형제들 케미가 좋다. 브로맨스로 보는 사람도 많음', likes: 90 },
      ],
    },
  },
  {
    name: '税后800去朝鲜求职（朝鲜皮+机制芯）',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '세후 800으로 조선 취업', title_zh: '税后800去朝鲜求职', category: '퓨전 판타지',
      description: '취업에 실패한 취준생이 조선으로 가서 왕의 재목을 키우는 임무를 맡는다.',
      reviews: [{ text: '연애 요소 없어요. 노맨스', likes: 15 }],
    },
  },
  {
    name: '我独自升级（实锤女主/结婚）',
    expect: ['剔除'],
    cand: {
      title_ko: '나 혼자만 레벨업', title_zh: '我独自升级', category: '현대 판타지',
      description: '헌터가 되어 던전을 오른다.',
      reviews: [
        { text: '후반에 여주가 생기고 결혼까지 한다', likes: 50 },
        { text: '아내와 가정을 꾸리는 결말이라니', likes: 20 },
      ],
    },
  },
  {
    name: '非洲叛军司令官（宏观军政地缘）',
    expect: ['待定'],
    cand: {
      title_ko: '아프리카 반란군 사령관이 되었다', title_zh: '成为非洲叛军司令官', category: '퓨전 판타지',
      description: '아프리카 부룬디에서 반란군을 이끌고 나라를 세워 전쟁과 외교, 경제를 다룬다.',
      reviews: [{ text: '노맨스. 여주 없음', likes: 10 }],
    },
  },
  {
    name: '你们被辩护了（离异重生不再婚+男配兄弟情）',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '你们被辩护了', category: '퓨전 판타지',
      description: '한 번 결혼했으나 이념 차이로 이혼했고, 환생한 뒤에도 재혼하지 않는다.',
      reviews: [{ text: '남캐들이 주인공을 엄청 챙기고 브로맨스 케미가 터진다', likes: 30 }],
    },
  },
  {
    name: '亡妻追忆且无男配关系',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '亡妻日记', category: '현대 판타지',
      description: '아내가 죽은 뒤 그리움을 안고 아내의 일기를 들고 여행을 떠난다.',
      reviews: [{ text: '연애 없음, 노맨스', likes: 6 }],
    },
  },
  {
    name: '女配倒贴（不行）',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '女配倒贴文', category: '퓨전 판타지',
      description: '평범한 주인공.',
      reviews: [{ text: '여캐가 먼저 대시하고 짝사랑하는 전개가 계속된다', likes: 20 }],
    },
  },
  {
    name: '女配倒贴但大乱炖（随意收）',
    expect: ['收'],
    cand: {
      title_ko: '', title_zh: '大乱炖群像', category: '퓨전 판타지',
      description: '',
      reviews: [{ text: '여캐가 먼저 대시하기도 하는데 대환장 다양한 CP로 다들 먹고 논다', likes: 20 }],
    },
  },
  {
    name: '官方言情分类 → 一票否决',
    expect: ['剔除'],
    cand: { title_ko: '', title_zh: '某罗曼史', category: '로맨스판타지', description: '', reviews: [] },
  },
  // ---- 质量口碑闸门 v1.2（合并样本 + 贝叶斯摊薄 + 证据强度 80/200） ----
  {
    name: '质量：Ridi 3.8 分仅 34 人 → 早期观察，不剔除',
    expect: ['待定', '收'],
    cand: {
      title_ko: '', title_zh: '蒸汽朝鲜', category: '퓨전 판타지', description: '조선에 회귀한 공돌이의 산업화.',
      reviews: [{ text: '노맨스. 여주 없음', likes: 5 }],
      ratings: [{ platform: 'ridi', avg: 3.8, scale: 5, count: 34, dist: [3, 2, 5, 14, 10] }],
    },
  },
  {
    name: '质量：328 人 4.1 分且低星 14% → 强证据剔除',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '来当明君吧', category: '퓨전 판타지', description: '조선으로 회귀.',
      reviews: [{ text: '노맨스', likes: 4 }],
      ratings: [{ platform: 'ridi', avg: 4.1, scale: 5, count: 328, dist: [13, 34, 30, 80, 171] }],
    },
  },
  {
    name: '质量：461 人 4.3 分 → 待定（口碑一般）',
    expect: ['待定'],
    cand: {
      title_ko: '', title_zh: '从魔界归来的天才魔法师', category: '퓨전 판타지', description: '마계에서 돌아온 마법사.',
      reviews: [{ text: '노맨스', likes: 4 }],
      ratings: [{ platform: 'ridi', avg: 4.3, scale: 5, count: 461, dist: [9, 19, 40, 120, 273] }],
    },
  },
  {
    name: '质量：4.8 分 8000 人 → 正常放行',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '口碑好书', category: '퓨전 판타지', description: '동료들과 함께 성장한다.',
      reviews: [{ text: '노맨스, 형제들 케미 좋음', likes: 40 }],
      ratings: [{ platform: 'ridi', avg: 4.8, scale: 5, count: 8041, dist: [95, 69, 158, 406, 7313] }],
    },
  },
  {
    name: '质量：两条低分差评说文笔差 → 文本可越级剔除',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '文笔差评书', category: '퓨전 판타지', description: '',
      reviews: [
        { text: '문체가 너무 어색하고 유치하다', likes: 12, rating: 1 },
        { text: '글발이 중2병 같아서 못 읽겠음', likes: 3, rating: 2 },
      ],
      ratings: [{ platform: 'ridi', avg: 4.5, scale: 5, count: 120, dist: [2, 4, 8, 26, 80] }],
    },
  },
  {
    name: '质量：「뻔한데 재밌다」夸句 → 不误杀',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '套路但好看', category: '퓨전 판타지', description: '',
      reviews: [{ text: '클리셰 뻔한데 꿀잼이라 못 끊겠다', likes: 30, rating: 5 }],
      ratings: [{ platform: 'ridi', avg: 4.8, scale: 5, count: 500, dist: [5, 5, 10, 30, 450] }],
    },
  },
  {
    name: '质量：套路/结构差评（灌水烂尾）→ 待定不否决',
    expect: ['待定'],
    cand: {
      title_ko: '', title_zh: '中后期灌水', category: '퓨전 판타지', description: '',
      reviews: [
        { text: '중반부터 지루하고 용두사미로 끝난다', likes: 25, rating: 2 },
        { text: '설정 구멍이 너무 많고 산으로 간다', likes: 8, rating: 2 },
      ],
      ratings: [{ platform: 'ridi', avg: 4.6, scale: 5, count: 400, dist: [6, 9, 15, 50, 320] }],
    },
  },
  {
    name: '质量：新书仅 12 人评分 4.9 → 早期观察，放行不否决',
    expect: ['收', '优先收', '待定'],
    cand: {
      title_ko: '', title_zh: '新连载', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 2 }],
      ratings: [{ platform: 'ridi', avg: 4.9, scale: 5, count: 12, dist: [0, 0, 0, 1, 11] }],
    },
  },
  {
    name: '质量：Naver 9.9/10 + Ridi 4.8 → 正常放行',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '双平台书', category: '퓨전 판타지', description: '동료 케미',
      reviews: [{ text: '노맨스', likes: 9 }],
      ratings: [
        { platform: 'naver', avg: 9.9, scale: 10, count: 200 },
        { platform: 'ridi', avg: 4.8, scale: 5, count: 3000, dist: [30, 40, 80, 250, 2600] },
      ],
    },
  },
  {
    name: '质量：Ridi 刚上 30 人 4.2 + Naver 9.8（折算封顶 40 人）→ 70 人仍不到 80，早期观察放行',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '新上架老书', category: '퓨전 판타지', description: '동료들과 성장',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [
        { platform: 'ridi', avg: 4.2, scale: 5, count: 30, dist: [2, 2, 3, 8, 15] },
        { platform: 'naver', avg: 9.8, scale: 10, count: 5000 },
      ],
    },
  },
  {
    name: '质量：180 人 4.15 分（中段）→ 只待定，不淘汰',
    expect: ['待定'],
    cand: {
      title_ko: '', title_zh: '中段人数书', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [{ platform: 'ridi', avg: 4.15, scale: 5, count: 180, dist: [4, 5, 11, 40, 120] }],
    },
  },
  {
    name: '质量：250 人 4.15 分（过 200 强线）→ 剔除',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '强证据低分书', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [{ platform: 'ridi', avg: 4.15, scale: 5, count: 250, dist: [10, 9, 13, 60, 158] }],
    },
  },
  {
    name: '质量：跨平台评分计入——Ridi 150 人 4.0 + Naver 9.9（折算 40 人）仍待定（不淘汰）',
    expect: ['待定'],
    cand: {
      title_ko: '', title_zh: 'Naver虚高书', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [
        { platform: 'ridi', avg: 4.0, scale: 5, count: 150, dist: [6, 3, 15, 46, 80] },
        { platform: 'naver', avg: 9.9, scale: 10, count: 0 },
      ],
    },
  },
  {
    name: '质量：跨平台评分计入——Ridi 仅 20 人 + Kakao 9.96/10(30万人) + Naver 9.9/10 → 折算 100 人，口碑良好放行',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '跨平台好评书', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [
        { platform: 'ridi', avg: 4.2, scale: 5, count: 20, dist: [0, 0, 1, 4, 15] },
        { platform: 'kakao', avg: 9.96, scale: 10, count: 300000 },
        { platform: 'naver', avg: 9.9, scale: 10, count: 0 },
      ],
    },
  },
  {
    name: '质量：跨平台低分拉低口碑——Ridi 200 人 4.6 + Naver 6.0/10(30人) → 修正分 4.43，待定复评',
    expect: ['待定'],
    cand: {
      title_ko: '', title_zh: '跨平台低分书', category: '퓨전 판타지', description: '',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [
        { platform: 'ridi', avg: 4.6, scale: 5, count: 200, dist: [0, 0, 10, 40, 150] },
        { platform: 'naver', avg: 6.0, scale: 10, count: 30 },
      ],
    },
  },
  {
    name: '质量：低分是「휴재/断更」更新问题 → 不算文笔雷，正常放行',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '断更书', category: '퓨전 판타지', description: '',
      reviews: [
        { text: '휴재가 너무 잦고 연재가 밀려서 별점 내림', likes: 15, rating: 1 },
        { text: '작가 잠수 타서 별점 낮춤', likes: 6, rating: 1 },
      ],
      ratings: [{ platform: 'ridi', avg: 4.6, scale: 5, count: 300, dist: [6, 0, 10, 40, 244] }],
    },
  },
  // ---- v1.4：老书重出 / 版本隔离 ----
  {
    name: '老书重出（old_reissue）250 人 4.0 低星 15% → 不因分数淘汰，只观察',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '老书重出例子', category: '퓨전 판타지', description: '동료들과 함께하는 모험.',
      old_reissue: true,
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [{ platform: 'ridi', avg: 4.0, scale: 5, count: 250, dist: [20, 18, 22, 50, 140] }],
    },
  },
  {
    name: '老书重出信号来自版本名「개정판」→ 自动识别，不因低分淘汰',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '정령왕 엘퀴네스', title_zh: '精灵王埃尔奎尼斯', category: '퓨전 판타지', description: '가족 같은 동료들의 이야기.',
      edition: '개정판',
      reviews: [{ text: '노맨스, 형제애 좋음', likes: 20 }],
      ratings: [{ platform: 'ridi', avg: 3.95, scale: 5, count: 320, dist: [25, 20, 30, 70, 175] }],
    },
  },
  {
    name: '老书重出但低分差评明确说文笔差 → 文本证据仍可淘汰',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '老书但文笔差', category: '퓨전 판타지', description: '',
      old_reissue: true,
      reviews: [
        { text: '문체가 너무 어색하고 유치하다', likes: 15, rating: 1 },
        { text: '글발이 중2병 같아서 못 읽겠음', likes: 4, rating: 2 },
      ],
      ratings: [{ platform: 'ridi', avg: 4.6, scale: 5, count: 300, dist: [8, 8, 14, 50, 220] }],
    },
  },
  {
    name: '同平台不同版本（개정판 vs 초판）评分不混算，只认主版本',
    expect: ['收', '优先收', '待定'],
    cand: {
      title_ko: '', title_zh: '两版本书', category: '퓨전 판타지', description: '',
      edition: '개정판',
      reviews: [{ text: '노맨스', likes: 3 }],
      ratings: [
        { platform: 'ridi', avg: 4.8, scale: 5, count: 260, dist: [3, 4, 8, 25, 220], edition: '개정판', primary: true },
        { platform: 'ridi', avg: 3.6, scale: 5, count: 400, dist: [60, 50, 80, 90, 120], edition: '초판' },
      ],
    },
  },
  {
    name: '跨平台：Ridi 评论没雷，KakaoPage 高赞评论实锤官配 → 剔除',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '跨平台实锤官配', category: '퓨전 판타지', description: '',
      reviews: [{ text: '그냥 재밌어요', likes: 5 }],
      platform_reviews: {
        kakao: { total: 1000, like: [
          { text: '후반에 여주가 생기고 결혼까지 한다', likes: 500, uid: 1 },
          { text: '아내와 가정을 꾸리는 결말이라니', likes: 320, uid: 2 },
        ], latest: [{ text: '후반에 여주가 생기고 결혼까지 한다', likes: 500, uid: 1 }] },
      },
    },
  },
  {
    name: '跨平台：Ridi 没评论，KakaoPage/Naver 评论无CP+兄弟情 → 收/优先收',
    expect: ['收', '优先收'],
    cand: {
      title_ko: '', title_zh: '跨平台无CP兄弟情', category: '퓨전 판타지', description: '',
      reviews: [],
      platform_reviews: {
        kakao: { total: 3000, like: [
          { text: '공식 커플은 없고 노맨스임. 형제들이랑 케미가 미친 듯', likes: 800, uid: 11 },
          { text: '여주 없음. 남캐들이 주인공을 엄청 챙긴다', likes: 450, uid: 12 },
        ] },
        naver: { total: 200, newest: [
          { text: '로맨스 전혀 없고 브로맨스로 보는 사람 많음', likes: 30, uid: 'n1' },
        ] },
      },
    },
  },
  {
    name: '跨平台：KakaoPage 高赞评论说文笔差 → 剔除',
    expect: ['剔除'],
    cand: {
      title_ko: '', title_zh: '跨平台文笔差评', category: '퓨전 판타지', description: '',
      reviews: [],
      ratings: [{ platform: 'ridi', avg: 4.6, scale: 5, count: 300, dist: [8, 8, 14, 50, 220] }],
      platform_reviews: {
        kakao: { total: 500, like: [
          { text: '문체가 너무 어색하고 유치해서 못 읽겠다', likes: 120, uid: 21 },
          { text: '글발이 중2병 같고 오글거린다', likes: 60, uid: 22 },
        ] },
      },
    },
  },
];

function runSelftest() {
  let fail = 0;
  for (const c of SELFTEST_CASES) {
    const r = classify(c.cand);
    const ok = c.expect.includes(r.verdict);
    if (!ok) fail++;
    console.log(`${ok ? 'PASS' : 'FAIL'} | ${c.name} | expect=${c.expect.join('/')} got=${r.verdict} (${r.code}) ${r.reason}`);
  }
  console.log(`\n${SELFTEST_CASES.length - fail}/${SELFTEST_CASES.length} passed`);
  return fail === 0;
}

// ---------- CLI ----------
function main() {
  const args = process.argv.slice(2);
  if (args.includes('--selftest')) {
    process.exit(runSelftest() ? 0 : 1);
  }
  const get = (flag) => { const i = args.indexOf(flag); return i >= 0 ? args[i + 1] : null; };
  const input = get('--input');
  if (!input) {
    console.error('用法: node filter_rules.mjs --input candidates.json --out result.json | --selftest');
    process.exit(2);
  }
  const data = JSON.parse(readFileSync(resolve(input), 'utf8'));
  const list = Array.isArray(data) ? data : (data.candidates || data.books || []);
  const items = list.map(classify);
  const summary = {};
  for (const it of items) summary[it.verdict] = (summary[it.verdict] || 0) + 1;
  const result = { rules_version: RULES_VERSION, generated_at: new Date().toISOString(), summary, items };
  const out = get('--out');
  if (out) writeFileSync(resolve(out), JSON.stringify(result, null, 1), 'utf8');
  console.log(JSON.stringify({ summary, total: items.length }));
  if (!out) console.log(JSON.stringify(items.slice(0, 3), null, 1));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) main();
