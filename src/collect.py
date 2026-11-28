#!/usr/bin/env python3
"""采集器 v4：宽进 + 分模式门槛

流水线：
  1) 发现：RSS 栏目源 / arXiv / OpenAlex / PMC，一次性抓候选（只看标题+摘要，不取正文）
  2) 筛选：主题词命中（标题+摘要）+ 时效 + 去重 + 来源质量排序
  3) 取文：按排名取正文（PDF 走 pdftotext，PMC 直接 XML 全文）
  4) 门槛：industry 模式（新能源/锂电池/外贸）min_words 低，depth 模式（瑜伽/藏传瑜伽/拙火定）要高
  5) 兜底：某主题不足 per_topic_min 时，放宽字数与时效再来一轮（配置里的 6B）
最终取舍交给本地打分（>=4 保留），采集层只负责把量做够、把明显无关的挡掉。
"""
import fcntl
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse, quote

import feedparser
import requests
import trafilatura
import yaml

BASE = Path(__file__).resolve().parent
CFG = yaml.safe_load((BASE / "sources.yaml").read_text(encoding="utf-8"))
OUT = BASE / CFG["paths"]["out"]
CACHE = BASE / CFG["paths"]["cache"]
LOGS = BASE / CFG["paths"]["logs"]
for d in (OUT, CACHE, LOGS):
    d.mkdir(parents=True, exist_ok=True)

SEEN_FILE = CACHE / "seen.json"
UA = CFG["user_agent"]
DELAY = float(CFG.get("request_delay", 3.0))
TIMEOUT = int(CFG.get("timeout", 30))
MAX_AGE = int(CFG.get("max_age_days", 30))
MAX_FUTURE = int(CFG.get("max_future_days", 7))
MAX_ENTRIES = int(CFG.get("max_entries_per_source", 8))
QUERIES_PER_SOURCE = int(CFG.get("queries_per_source", 4))
DAILY_TARGET = int(os.environ.get("COLLECT_TARGET", CFG.get("daily_target", 500)))
PER_TOPIC_MIN = int(CFG.get("per_topic_min", 3))
THRESHOLDS = CFG.get("thresholds", {})
JOURNAL_OK = re.compile(CFG.get("journal_whitelist", "."), re.I)

BRIEF_RE = re.compile(CFG["filters"]["drop_brief_titles"], re.I)
LIST_RE = re.compile(CFG["filters"]["drop_list_titles"], re.I)

TOPICS = {t["id"]: t for t in CFG["topics"]}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en;q=0.9,zh-CN;q=0.8",
})

_last = [0.0]
_robots = {}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def _wait():
    gap = DELAY - (time.time() - _last[0])
    if gap > 0:
        time.sleep(gap)


def polite_get(url, **kw):
    _wait()
    try:
        return SESSION.get(url, timeout=TIMEOUT, **kw)
    finally:
        _last[0] = time.time()


def robots_allows(url):
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        return False
    origin = f"{p.scheme}://{p.netloc}"
    rp = _robots.get(origin)
    if rp is None:
        from urllib.robotparser import RobotFileParser
        rp = RobotFileParser()
        try:
            resp = polite_get(origin + "/robots.txt")
            rp.parse(resp.text.splitlines() if resp.status_code == 200 else [])
        except Exception:
            rp.parse([])
        _robots[origin] = rp
    try:
        return rp.can_fetch(UA, url)
    except Exception:
        return True


def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_seen(seen):
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SEEN_FILE)


def min_words(topic, relaxed=False):
    base = THRESHOLDS.get(topic.get("mode", "industry"), {}).get("min_words", 250)
    return int(base * 0.5) if relaxed else int(base)


def age_limit(topic, source, relaxed=False):
    days = int(source.get("max_age_days", topic.get("max_age_days", MAX_AGE)))
    return days * 3 if relaxed else days


def queries_for(topic):
    qs = topic.get("queries") or []
    if not qs:
        return []
    start = datetime.now().toordinal() % len(qs)
    rotated = [qs[(start + i) % len(qs)] for i in range(len(qs))]
    return rotated[:QUERIES_PER_SOURCE]


# ---------------- discovery ----------------

def disc_rss(source):
    topic = TOPICS[source["topic"]]
    try:
        parsed = feedparser.parse(polite_get(source["url"]).content)
    except Exception as exc:
        log(f"  ! RSS {source['name']}: {exc.__class__.__name__}")
        return []
    items = []
    for e in parsed.entries[: MAX_ENTRIES * 6]:
        items.append({
            "title": (e.get("title") or "").strip(),
            "url": e.get("link", ""),
            "date": feed_date(e),
            "summary": re.sub("<[^>]+>", " ", e.get("summary") or "")[:1200],
            "topic": topic, "source": source, "pdf": "", "pre_text": "",
        })
    return items


def disc_arxiv(source):
    topic = TOPICS[source["topic"]]
    items = []
    for q in queries_for(topic):
        url = ("http://export.arxiv.org/api/query?search_query="
               + quote(build_arxiv_query(q))
               + "&start=0&max_results=25&sortBy=submittedDate&sortOrder=descending")
        try:
            parsed = feedparser.parse(polite_get(url).content)
        except Exception as exc:
            log(f"  ! arXiv {q[:30]}: {exc.__class__.__name__}")
            continue
        for e in parsed.entries:
            pdf = ""
            for link in e.get("links", []) or []:
                if link.get("type") == "application/pdf" or str(link.get("href", "")).endswith(".pdf"):
                    pdf = link.get("href", "")
                    break
            items.append({"title": (e.get("title") or "").strip().replace("\n", " "),
                          "url": e.get("link", ""), "date": feed_date(e),
                          "summary": re.sub(r"\s+", " ", e.get("summary") or "")[:1200],
                          "topic": topic, "source": source, "pdf": pdf, "pre_text": ""})
    return items


def disc_openalex(source):
    topic = TOPICS[source["topic"]]
    days = int(source.get("max_age_days", topic.get("max_age_days", MAX_AGE)))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    items = []
    for q in queries_for(topic):
        url = ("https://api.openalex.org/works?filter=title_and_abstract.search:"
               + quote(q) + ",from_publication_date:" + since + ",is_oa:true"
               + "&sort=publication_date:desc&per-page=25")
        try:
            data = polite_get(url).json()
        except Exception as exc:
            log(f"  ! OpenAlex {q[:30]}: {exc.__class__.__name__}")
            continue
        for w in data.get("results", []):
            loc = w.get("best_oa_location") or {}
            venue = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
            items.append({"title": (w.get("title") or "").strip(),
                          "url": w.get("doi") or w.get("id") or "",
                          "date": iso_date(w.get("publication_date")),
                          "summary": (rebuild_abstract(w.get("abstract_inverted_index")) or "")[:1200],
                          "topic": topic, "source": source, "pdf": loc.get("pdf_url") or "",
                          "pre_text": "", "venue": venue})
    return items


def disc_pmc(source):
    topic = TOPICS[source["topic"]]
    items = []
    for q in queries_for(topic):
        term = f'({q}) AND ("open access"[filter])'
        es = ("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pmc&retmode=json"
              "&sort=date&retmax=12&term=" + quote(term))
        try:
            ids = polite_get(es).json()["esearchresult"]["idlist"]
        except Exception as exc:
            log(f"  ! PMC {q[:30]}: {exc.__class__.__name__}")
            continue
        if not ids:
            continue
        ef = ("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&retmode=xml&id="
              + ",".join(ids))
        try:
            xml = polite_get(ef).content
        except Exception as exc:
            log(f"  ! PMC efetch: {exc.__class__.__name__}")
            continue
        items.extend(parse_pmc(xml, source, topic))
    return items


def parse_pmc(xml_bytes, source, topic):
    out = []
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return out
    for art in root.iter("article"):
        def txt(el):
            return " ".join("".join(el.itertext()).split()) if el is not None else ""
        title = txt(art.find(".//article-title"))
        abstract = " ".join(txt(a) for a in art.findall(".//abstract"))
        body = " ".join(txt(p) for p in art.findall(".//body//p"))
        doi, pmcid, journal = "", "", txt(art.find(".//journal-title"))
        for aid in art.findall(".//article-id"):
            kind = aid.get("pub-id-type")
            if kind == "doi":
                doi = txt(aid)
            elif kind == "pmc":
                pmcid = txt(aid)
        url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else (
            f"https://doi.org/{doi}" if doi else "")
        date = None
        for pd in art.findall(".//pub-date"):
            y, m, d = txt(pd.find("year")), txt(pd.find("month")), txt(pd.find("day"))
            if y:
                try:
                    date = datetime(int(y), int(m or 1), int(d or 1), tzinfo=timezone.utc)
                    break
                except Exception:
                    pass
        out.append({"title": title, "url": url, "date": date or datetime.now(timezone.utc),
                    "summary": abstract[:1200], "topic": topic, "source": source,
                    "pdf": "", "pre_text": (abstract + "\n\n" + body).strip()[:40000],
                    "venue": journal})
    return out


STOP = {"the", "and", "for", "with", "from", "into", "about", "that", "this", "these",
        "new", "study", "review", "research", "practice", "evidence"}


def build_arxiv_query(q):
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z-]{2,}", q) if w.lower() not in STOP]
    words = words[:3] or re.findall(r"[A-Za-z][A-Za-z-]{2,}", q)[:2]
    return " AND ".join(f"all:{w}" for w in words)


def rebuild_abstract(inv):
    if not inv:
        return ""
    pos = {}
    for word, idxs in inv.items():
        for i in idxs:
            pos[i] = word
    return " ".join(pos[i] for i in sorted(pos))


def feed_date(entry):
    for key in ("published_parsed", "updated_parsed"):
        val = entry.get(key)
        if val:
            try:
                return datetime(*val[:6], tzinfo=timezone.utc)
            except Exception:
                pass
    return datetime.now(timezone.utc)


def iso_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


# ---------------- full text ----------------

def pdf_text(url):
    try:
        resp = polite_get(url)
        if resp.status_code != 200:
            return ""
        if "pdf" not in (resp.headers.get("Content-Type") or "").lower() \
                and not url.lower().endswith(".pdf") and not resp.content.startswith(b"%PDF"):
            return ""
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
            fh.write(resp.content)
            tmp = fh.name
        try:
            out = subprocess.run(["pdftotext", "-layout", "-q", tmp, "-"],
                                 capture_output=True, timeout=120)
            return out.stdout.decode("utf-8", "ignore")
        finally:
            Path(tmp).unlink(missing_ok=True)
    except Exception as exc:
        log(f"  ! PDF {exc.__class__.__name__}")
        return ""


def html_text(url):
    if not robots_allows(url):
        return ""
    try:
        resp = polite_get(url)
        if resp.status_code != 200 or not resp.text:
            return ""
        return trafilatura.extract(resp.text, url=url, include_comments=False,
                                   include_tables=True, favor_recall=True) or ""
    except Exception as exc:
        log(f"  ! HTML {exc.__class__.__name__}")
        return ""


def fetch_text(item):
    if item.get("pre_text") and len(item["pre_text"]) > 800:
        return item["pre_text"]
    if item.get("pdf"):
        t = pdf_text(item["pdf"])
        if len(t) > 800:
            return t
    if item.get("url"):
        return html_text(item["url"])
    return ""


# ---------------- filters / output ----------------

def looks_like_list(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if len(lines) < 20:
        return False
    bullets = sum(1 for l in lines if l.startswith(("-", "*", "•")))
    return bullets >= 12 and bullets / len(lines) > 0.3


def safe_name(text, limit=70):
    text = re.sub(r"[\r\n\t]+", " ", text or "")
    text = re.sub(r'[\\/:*?"<>|\s]+', "-", text).strip("-")
    return (text[:limit] or "untitled").strip("-")


def write_md(item, text):
    topic, source = item["topic"], item["source"]
    stamp = item["date"].strftime("%Y-%m-%d")
    title = item["title"] or "untitled"
    target = OUT / f"{stamp}-{safe_name(title)}.md"
    if target.exists():
        target = OUT / f"{stamp}-{safe_name(title)}-{int(time.time()) % 10000}.md"
    words = len(text.split())
    front = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"url: {item['url']}",
        f"date: {stamp}",
        f"source: {source['name']}",
        f"source_quality: {source.get('quality', '')}",
        f"keyword: {topic['label']}",
        f"topic: {topic['id']}",
        f"mode: {topic.get('mode', 'industry')}",
        f"words: {words}",
        f"venue: {json.dumps(item.get('venue', ''), ensure_ascii=False)}",
        f"tags: [{topic['label']}, {source['name']}, {source['type']}]",
        "---",
        "",
    ]
    target.write_text("\n".join(front) + text[:40000] + "\n", encoding="utf-8")
    return target, words


DISCOVER = {"rss": disc_rss, "arxiv": disc_arxiv, "openalex": disc_openalex, "pmc": disc_pmc}


def main():
    started = time.time()
    lock_file = open(CACHE / "run.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("另一实例正在运行，退出")
        return 0

    seen = load_seen()
    run_log = LOGS / f"run-{datetime.now():%Y%m%d}.jsonl"
    stats = {"discovered": 0, "screened": 0, "saved": 0, "skipped": 0, "failed": 0}
    per_topic = {tid: 0 for tid in TOPICS}

    # ---- 阶段 1：发现 + 粗筛 ----
    candidates = []
    for source in CFG["sources"]:
        fn = DISCOVER.get(source.get("type"))
        topic = TOPICS.get(source.get("topic"))
        if not fn or not topic:
            log(f"  ! 跳过来源 {source.get('name')}")
            continue
        log(f"发现 {source['name']} ({source['type']}) / {topic['label']}")
        items = fn(source)
        stats["discovered"] += len(items)
        log(f"  候选 {len(items)}")
        pattern = topic.get("match")
        for it in items:
            if not it["title"] or not it["url"]:
                continue
            hay = it["title"] + " " + (it.get("summary") or "")
            if pattern and not re.search(pattern, hay, re.I):
                continue
            # 标题级闸门：depth 主题与学术源必须标题命中，避免「摘要里提过一次」的蹭题
            if pattern and (topic.get("mode") == "depth"
                            or it["source"]["type"] in ("arxiv", "openalex", "pmc")):
                if not re.search(pattern, it["title"], re.I):
                    continue
            if BRIEF_RE.search(it["title"]) or LIST_RE.search(it["title"]):
                continue
            age = (datetime.now(timezone.utc) - it["date"]).days
            if age > age_limit(topic, source) or it["date"] > datetime.now(timezone.utc) + timedelta(days=MAX_FUTURE):
                continue
            # depth 主题优先同领域期刊（白名单只在有 venue 时生效）
            if topic.get("mode") == "depth" and it.get("venue"):
                if not JOURNAL_OK.search(it["venue"]):
                    continue
            key = "title:" + re.sub(r"\W+", "", it["title"].lower())[:80]
            if it["url"] in seen or key in seen:
                continue
            seen[key] = datetime.now(timezone.utc).isoformat()
            candidates.append(it)
            stats["screened"] += 1
        log(f"  通过粗筛累计 {stats['screened']}")

    # 按主题分池：池内按「来源偏好 + 质量 + 时效」排序，跨主题轮转取文，
    # 避免高质量学术源把某个主题的配额吃光（v4 首测时藏传/拙火为 0 就是这个原因）。
    PREF = {"industry": {"rss": 0, "openalex": 1, "arxiv": 2, "pmc": 3},
            "depth": {"pmc": 0, "openalex": 1, "rss": 2, "arxiv": 3}}
    pools = {}
    for it in candidates:
        pools.setdefault(it["topic"]["id"], []).append(it)
    for tid, pool in pools.items():
        pref = PREF.get(TOPICS[tid].get("mode", "industry"), {})
        pool.sort(key=lambda x: (pref.get(x["source"]["type"], 9),
                                 -int(x["source"].get("quality", 3)),
                                 -x["date"].timestamp()))

    targets = CFG.get("topic_targets", {})
    quota = {tid: int(targets.get(tid, DAILY_TARGET)) for tid in pools}
    saved_topic = {tid: 0 for tid in pools}
    log("主题配额: " + ", ".join(f"{TOPICS[t]['label']}={quota[t]}" for t in pools))

    while stats["saved"] < DAILY_TARGET:
        progressed = False
        for tid in list(pools):
            if saved_topic[tid] >= quota[tid]:
                continue
            pool = pools[tid]
            while pool:
                it = pool.pop(0)
                topic = it["topic"]
                text = fetch_text(it)
                if not text:
                    stats["failed"] += 1
                    continue
                words = len(text.split())
                if words < min_words(topic):
                    stats["skipped"] += 1
                    continue
                if CFG["filters"].get("list_page") and looks_like_list(text):
                    stats["skipped"] += 1
                    continue
                path, words = write_md(it, text)
                seen[it["url"]] = datetime.now(timezone.utc).isoformat()
                stats["saved"] += 1
                saved_topic[tid] += 1
                per_topic[tid] += 1
                progressed = True
                log(f"  + {topic['label']} {words}词 {path.name[:48]}")
                break
        if not progressed:
            break

    # ---- 阶段 3：兜底（6B：某主题不足 per_topic_min 就放宽再来）----
    for tid, count in list(per_topic.items()):
        if count >= PER_TOPIC_MIN or stats["saved"] >= DAILY_TARGET:
            continue
        topic = TOPICS[tid]
        log(f"兜底 {topic['label']}（已有 {count}，目标 {PER_TOPIC_MIN}）")
        need = min_words(topic, relaxed=True)
        for source in [s for s in CFG["sources"] if s["topic"] == tid]:
            fn = DISCOVER.get(source.get("type"))
            if not fn:
                continue
            for it in fn(source):
                if per_topic[tid] >= PER_TOPIC_MIN:
                    break
                hay = it["title"] + " " + (it.get("summary") or "")
                p = topic.get("match")
                if p and not re.search(p, hay, re.I):
                    continue
                if it["url"] in seen:
                    continue
                # 兜底也不能放过简报/清单/促销标题（此前绕过，导致 Black Friday 促销混入）
                if BRIEF_RE.search(it["title"]) or LIST_RE.search(it["title"]):
                    continue
                text = fetch_text(it)
                if not text or len(text.split()) < need:
                    continue
                path, words = write_md(it, text)
                seen[it["url"]] = datetime.now(timezone.utc).isoformat()
                stats["saved"] += 1
                per_topic[tid] += 1
                log(f"  + 兜底 {topic['label']} {words}词 {path.name[:50]}")
            if per_topic[tid] >= PER_TOPIC_MIN:
                break

    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(CFG["cache_retention_days"]))).isoformat()
    save_seen({k: v for k, v in seen.items() if str(v) >= cutoff})

    summary = {
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **stats,
        "per_topic": per_topic,
        "seconds": round(time.time() - started, 1),
        "peak_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
    }
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    with open(LOGS / "summary.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
