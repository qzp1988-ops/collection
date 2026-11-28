# VPS 信息采集器（Markdown Collector）

从多个公开学术与资讯源发现候选文章，按主题筛选、取全文、做质量门槛，输出带 frontmatter 的 Markdown 文件，供后续 PBOS 收件与知识库使用。

## 结构与流水线

```
collect.py        主流程：发现 → 筛选 → 取文 → 门槛 → 兜底
resolver.py       URL 解析（DOI / PMC / 跳转链）
sources.yaml      源、主题、阈值、每日目标等配置
```

流程（`collect.py` 头注释）：

1. **发现**：RSS 栏目源 / arXiv / OpenAlex / PMC，一次性抓候选（只看标题+摘要，不取正文）
2. **筛选**：主题词命中（标题+摘要）+ 时效 + 去重 + 来源质量排序
3. **取文**：按排名取正文（PDF 走 `pdftotext`，PMC 直接取 XML 全文）
4. **门槛**：`industry` 模式（新能源/锂电/外贸）低字数门槛；`depth` 模式（瑜伽/藏传瑜伽/拙火定）要求高字数
5. **兜底**：某主题不足 `per_topic_min` 时放宽字数与时效再跑一轮，最终取舍交给本地打分

## 运行环境

- Python 3.10+
- 系统依赖：`pdftotext`（poppler-utils）
- Python 依赖见 `requirements.txt`

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python collect.py
```

## 定时执行

`/etc/cron.d/vps-collector`（示例见 `deploy/vps-collector.cron.example`）：

```
0 3 * * * root nice -n 10 /opt/collector/venv/bin/python /opt/collector/collect.py >> /opt/collector/logs/cron.log 2>&1
```

## 输出

- 正文：`<out>/<日期>-<标题>.md`，YAML frontmatter 字段：
  `date, keyword, mode, source, source_quality, tags, title, topic, url, venue, words`
- 运行摘要：`logs/summary.jsonl`，字段：
  `time, discovered, screened, saved, skipped, failed, per_topic, seconds, peak_mb`
- 单次运行日志：`logs/run-YYYYMMDD.jsonl`

### 对接 PBOS 收件契约（`source/url/summary/tags`）

| PBOS 字段 | 来源 | 说明 |
|---|---|---|
| `source` | `venue`（缺失回退 `source`） | 站点/期刊名 |
| `url` | `url` | 原始链接 |
| `tags` | `tags` + `topic` | 合并去重 |
| `summary` | 正文首段截断（建议 ≤300 字） | frontmatter 无摘要字段，需生成 |
| `external_id` | `url` 的稳定哈希 | 幂等与去重 |

## 配置要点（`sources.yaml`）

顶层键：`topics, sources, topic_targets, thresholds, daily_target, per_topic_min, queries_per_source, max_entries_per_source, journal_whitelist, max_age_days`，另含 `paths`（`out/cache/logs` 相对路径）。

## 运维

- 日志：`logs/cron.log`、`logs/summary.jsonl`
- 缓存：`cache/`（可删，删后重新抓取）
- 产出：`out/`（Markdown 正文，不进版本库）

## 安全与边界

- 仅访问公开源；不抓取需登录内容，不做逆向或规避限流
- 本仓库公开：**不得放入任何凭据、服务器地址、私有数据或真实采集正文**
- 采集产出与日志留在运行机器，不入库
