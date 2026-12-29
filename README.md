# korean-novel

GitHub Pages 上的韩文网络小说书库（优先收录无 CP 类）。数据来自飞书多维表格的网友提交，由 GitHub Actions 自动同步、更新连载状态，并用一套规则流水线从 Ridi 榜单里筛新候选，生成一张审核页供人工定夺。

网站：https://005101.xyz

## 目录

| 路径 | 作用 |
| --- | --- |
| `index.html` `books.js` | 网站。`books.js` 由同步脚本生成，不要手改 |
| `books.json` | 书库完整数据（含链接）。已核实的书在 `books.js` 里不带链接，只在 `books.json` 里保留 |
| `reviewed.json` | 审核决定记录（审核页导出后才会有）。点过「删除」的书进回收站靠它 |
| `scripts/sync.mjs` | 飞书多维表格 → `books.json` / `books.js` / `screen/vocab.json` |
| `scripts/update_status.mjs` | 每天检查连载 / 完结 / 停更，只改 `status` 和 `updated_at` |
| `screen/screen.py` | 抓 Ridi 榜单 → 跨平台匹配 → 规则粗筛 → 作者核查 → 生成审核页 `review.html` |
| `screen/filter_rules.mjs` | 规则引擎。`node screen/filter_rules.mjs --selftest` 可自测 |
| `screen/seen_ids.json` | 抓过的书号 + 候选档案（回收站 / 搁置区的数据源）+ 在库连载书的抽检基线 |
| `screen/zh_hints.json` | 人工预填的中文译名（键可以写 Ridi 书号或韩文书名） |
| `screen/vocab.json` | 飞书字段的选项词表（衍生 / 平台），由 Sync 生成 |
| `.github/workflows/` | 见下表 |

## 四个工作流

| 工作流 | 触发 | 做什么 |
| --- | --- | --- |
| Sync from Feishu | 每 3 小时 / 手动 | 读提交表和反馈表，合并进书库；同名投稿视为同一本；待核实满 N 天自动转已核实；有效纠错标「有争议」并退回待核实 |
| Update Book Status | 每天 UTC 21:10 / 手动（可 dry run） | 按 Ridi / KakaoPage / Naver 官方页判断完结、休载、停更；抓不到的书保留原状态 || Screen Candidates | 手动 | 从 Ridi「판타지 웹소설」榜抓新候选，生成审核页（Actions 制品 `review-page`，14 天后清掉），并把 `seen_ids.json` 提交回仓库 |

## 审核流程

1. Actions → Screen Candidates → Run workflow。`count` = 抓多少本新候选（建议 20~30），`period` = 榜单周期，`recheck` = 把档案里最近 N 本重新审一遍（默认 0）。
2. 跑完下载制品 `review-page`，得到 `review.html`，用浏览器打开（手机也能直接看）。
3. 每张卡：看标题、判定理由、评论证据和作者其他作品；核对中文译名、其它平台链接、衍生；点「保留」或「删除」。没把握就空着（= 搁置）。
4. 页面底部的「AI 评论分析」是可选的：复制评论包粘给任意网页模型，把回复粘回来解析，只显示建议，不改判定。
5. 点「导出书库」，会下载 `books.json`、`books.js`、`reviewed.json` 三个文件，一起上传到仓库根目录覆盖。

> 导出基于生成审核页时的书库快照。如果之后飞书同步又提交过新版本，上传前请重新跑一轮 Screen Candidates，以免覆盖掉新改动。

## 回收站和搁置区

- **回收站**：只收你在 `reviewed.json` 里点过「删除」、且不在书库的书。点「保留」可以加回书库。
- **搁置区**：抓过但没点保留也没点删除的书。不算删除，想重看评论就把 `recheck` 填成 30 再跑一轮。
- `reviewed.json` 没上传时回收站永远为空。

## 本地运行

```bash
# 同步（需要 FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_APP_TOKEN / 两个 TABLE_ID 等环境变量）
node scripts/sync.mjs

# 筛选（需要 node；curl_cffi 可选，装不上会自动退回普通抓取）
python3 screen/screen.py --count 20 --period WEEKLY --out review.html
```

## 常见问题

- **页面上只有 recheck 的书**：榜单这段里的书都已收录或抓过。把 `period` 换成 `DAILY` / `MONTHLY`，或把 `offset` 往后填。
- **某个平台整轮没匹配到**：日志里有「连续失败 3 次，本轮后面不再请求它」——该平台限流了，保险丝自动放弃，其它平台照常。
- **中文译名是空的**：机器翻译接口不通时会自动停掉，不影响其它流程，手动填即可。
- **`seen_ids.json` 读不出来**：文件损坏（多半是上传时截断）。脚本会直接停止而不是覆盖它，到 GitHub 上把文件恢复成上一版再跑。
- **规则引擎自测**：`node screen/filter_rules.mjs --selftest`，33 个用例全过才算正常。
