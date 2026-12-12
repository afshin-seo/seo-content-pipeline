"""SERP-driven content brief (stage 2 of the pipeline, English sites).

Before an article is written or edited, this module studies what already ranks for the keyword:
  1. Google SERP for the main keyword + its related keywords, from a SERP API (Serper.dev, env SERPER_API_KEY), cached 14 days
     -> organic results, People-Also-Ask, related searches. Any other SERP provider can be plugged into serp().
  2. fetches the top-ranking competitor pages and extracts their heading structure, word count, tables/lists, and the terms/entities they share
  3. computes LSI candidates (n-grams shared by most competitors), entities (named things / acronyms), outline consensus, PAA list
  4. one Claude call turns that data into a brief: intent, angle, outline, must-answer questions, entities, LSI, gaps, target length
  5. brief_block() returns the text appended to the writer's prompt; coverage() scores a finished draft against the brief

If the data is too thin (SERP blocked / few questions) the brief records a TOOL REQUEST: which of KeywordTool / KWFinder / Semrush the
user should check by hand (see `python serp_brief.py --pending`). Unattended runs never block on it.

CLI:   python serp_brief.py "keyword" [--related "a|b|c"] [--project example] [--force] [--no-llm]
       python serp_brief.py --pending        # open tool requests
Kill switch: env SERP_BRIEF=0. Output is a brief only -- competitor text is analysed, never copied.
"""
import collections
import datetime as dt
import hashlib
import html as _html
import json
import math
import os
import re
import statistics
import sys
import time
from urllib.parse import urlparse

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "serp_cache")
BRIEFS = os.path.join(HERE, "briefs")
REQUESTS_FILE = os.path.join(CACHE, "tool_requests.json")
os.makedirs(CACHE, exist_ok=True); os.makedirs(BRIEFS, exist_ok=True)
SERP_TTL_DAYS, PAGE_TTL_DAYS, BRIEF_TTL_DAYS = 14, 14, 30

sys.path.insert(0, HERE)
import config as _config  # noqa: E402

# site key -> {"domain", "location"} (from config/projects.json)
PROFILES = {k: {"domain": v.get("domain", ""), "location": v.get("location", "")} for k, v in _config.projects().items()}
SKIP_CRAWL = ("youtube.", "pinterest.", "facebook.", "instagram.", "tiktok.", "reddit.", "quora.", "twitter.", "x.com", "linkedin.", "amazon.", "ebay.", "walmart.",
              "homedepot.com/p/", "lowes.com/pd/")
STOP = set("""a an the and or but if then else of to in on at by for with from as is are was were be been being it its this that these those there their they them we our you your he she his her
i me my not no yes do does did done have has had having will would can could should may might must shall than so such into onto over under about above below between through during before after
again further once here when where why how all any both each few more most other some own same too very just also only up down out off per via etc vs one two three four five six seven eight nine ten
new best top get make makes made need needs use used using like see find look learn read click contact call free quote estimate request near me home page site menu skip content cookies privacy policy terms
share facebook twitter pinterest email print comments comment reply leave related posts post read more subscribe newsletter copyright reserved rights""".split())
JUNK_HEAD = re.compile(r"^(related|share|comments?|leave a reply|search|menu|navigation|contact|get a free|call us|subscribe|about the author|recent posts|categories|tags|sidebar|"
                       r"follow us|resources|quick links|our services|footer|newsletter|you may also|more from|popular|trending|table of contents|references|sources)\b", re.I)
JUNK_ENTITY = set("The This That These Those Our We You Your They It Its And But For With From Call Contact Get Free Learn Read More Click Here See Home About Blog Services Menu Search Share Facebook "
                  "Twitter Pinterest Email Print Reply Comments Comment Leave Posted Updated Written Author Related Next Previous Back Top Skip Content Privacy Policy Terms Cookie Cookies "
                  "Request Quote Estimate Today Now Yes No Why How What When Where Who Which Can Does Do Is Are Will Should Many Most Some Each Every Also However Therefore Because "
                  "Monday Tuesday Wednesday Thursday Friday Saturday Sunday January February March April May June July August September October November December".split())
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}


# ------------------------------------------------------------------ small helpers
def enabled():
    return os.environ.get("SERP_BRIEF", "1") != "0"


def detect_project():
    """The site key: env SEO_PROJECT, else the configured project whose folder contains the current directory / script."""
    if os.environ.get("SEO_PROJECT"):
        return os.environ["SEO_PROJECT"]
    hay = (os.getcwd() + "|" + os.path.abspath(sys.argv[0] if sys.argv and sys.argv[0] else "")).lower()
    for key, p in _config.projects().items():
        d = os.path.abspath(os.path.join(_config.HOME, p.get("dir") or key)).lower()
        if d in hay:
            return key
    return None


def profile(project=None):
    return PROFILES.get(project or detect_project() or "", {"domain": "", "location": ""})


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:70]


def _fresh(path, days):
    return os.path.exists(path) and (time.time() - os.path.getmtime(path)) < days * 86400


def _serper_key():
    k = os.environ.get("SERPER_API_KEY", "").strip()
    if k:
        return k
    for p in [os.path.join(HERE, ".env"), os.path.join(os.path.dirname(HERE), ".env")]:
        try:
            for line in open(p, encoding="utf-8", errors="ignore"):
                if line.startswith("SERPER_API_KEY="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
        except OSError:
            continue
    return ""


def _norm_tokens(s):
    return [t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in STOP]


def _jacc(a, b):
    a, b = set(a), set(b)
    return len(a & b) / max(1, len(a | b))


# ------------------------------------------------------------------ SERP
class SerpUnavailable(RuntimeError):
    pass


def serp(query, location="", gl="us", hl="en", num=10, force=False, page=1):
    """Google SERP from the Serper.dev API (env SERPER_API_KEY), cached SERP_TTL_DAYS days under serp_cache/.
    Raises SerpUnavailable when no key / no data; every caller then carries on without SERP data ("SERP not checked").
    To use another provider, replace the request below and return the same dict shape."""
    key = hashlib.sha1(f"{query.lower()}|{location}|{gl}|{hl}|{num}|{page}".encode()).hexdigest()[:16]
    path = os.path.join(CACHE, f"serp_{key}.json")
    if not force and _fresh(path, SERP_TTL_DAYS):
        d = json.load(open(path, encoding="utf-8"))
        if d.get("organic"):
            return d
    if os.environ.get("SERP_SOURCE", "serper").lower() == "off":
        raise SerpUnavailable("SERP lookups switched off (SERP_SOURCE=off)")
    api = _serper_key()
    if not api:
        raise SerpUnavailable("no SERPER_API_KEY found")
    payload = {"q": query, "gl": gl, "hl": hl, "num": num}
    if page > 1:
        payload["page"] = page
    if location:
        payload["location"] = location
    last = None
    for i in range(3):
        try:
            r = requests.post("https://google.serper.dev/search", headers={"X-API-KEY": api, "Content-Type": "application/json"}, json=payload, timeout=40)
            if r.status_code in (401, 402, 403):
                raise SerpUnavailable(f"Serper refused ({r.status_code}): {r.text[:120]}")
            r.raise_for_status()
            j = r.json(); break
        except SerpUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc; time.sleep(3 * (i + 1))
    else:
        raise SerpUnavailable(f"Serper failed: {last}")
    out = {"query": query, "location": location, "fetched": dt.date.today().isoformat(), "credits": j.get("credits"),
           "organic": [{"pos": o.get("position"), "title": o.get("title", ""), "link": o.get("link", ""), "snippet": o.get("snippet", "")} for o in j.get("organic", [])],
           "paa": [{"q": p.get("question", ""), "a": p.get("snippet", ""), "src": p.get("link", ""), "src_title": p.get("title", "")} for p in j.get("peopleAlsoAsk", [])],
           "related": [x.get("query", "") for x in j.get("relatedSearches", [])],
           "answer_box": j.get("answerBox", {}), "kg": j.get("knowledgeGraph", {})}
    json.dump(out, open(path, "w", encoding="utf-8"), indent=1)
    return out


# ------------------------------------------------------------------ competitor pages
def fetch_page(url, force=False):
    path = os.path.join(CACHE, "page_" + hashlib.sha1(url.encode()).hexdigest()[:16] + ".json")
    if not force and _fresh(path, PAGE_TTL_DAYS):
        return json.load(open(path, encoding="utf-8"))
    res = {"url": url, "ok": False}
    try:
        r = requests.get(url, headers=UA, timeout=20)
        if r.status_code == 200 and "html" in r.headers.get("content-type", "").lower() and len(r.content) < 3_000_000:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(r.text, "lxml")
            for t in soup(["script", "style", "noscript", "iframe", "svg", "form", "nav", "footer", "header", "aside"]):
                t.decompose()
            root = soup.find("article") or soup.find("main") or soup.body or soup
            if len(root.get_text(" ").split()) < 300:
                root = soup.body or soup
            heads = []
            for h in root.find_all(["h1", "h2", "h3"]):
                tx = re.sub(r"\s+", " ", h.get_text(" ")).strip()
                if 4 <= len(tx) <= 140 and not JUNK_HEAD.match(tx):
                    heads.append([h.name, tx])
            text = re.sub(r"\s+", " ", root.get_text(" ")).strip()
            res = {"url": url, "ok": True, "title": (soup.title.string or "").strip() if soup.title else "", "headings": heads, "text": text[:60000],
                   "words": len(text.split()), "tables": len(root.find_all("table")), "lists": len(root.find_all(["ul", "ol"])),
                   "faq_schema": "FAQPage" in r.text}
    except Exception as exc:  # noqa: BLE001
        res["error"] = str(exc)[:120]
    json.dump(res, open(path, "w", encoding="utf-8"))
    return res


# ------------------------------------------------------------------ analysis
def _ngrams(text, kw_tokens):
    toks = re.findall(r"[a-z0-9][a-z0-9'\-]*", text.lower())
    grams = set()
    for n in (1, 2, 3):
        for i in range(len(toks) - n + 1):
            g = toks[i:i + n]
            if g[0] in STOP or g[-1] in STOP or all(t in STOP for t in g):
                continue
            if sum(1 for t in g if t in STOP) > (1 if n == 3 else 0):
                continue
            if any(t.isdigit() for t in g) or any(len(t) < 3 for t in g):
                continue
            grams.add(" ".join(g))
    return grams


def lsi_candidates(docs, keyword, top=40):
    n = len(docs)
    if n < 2:
        return []
    kw_t = set(_norm_tokens(keyword))
    df = collections.Counter(); tf = collections.Counter()
    for d in docs:
        g = _ngrams(d["text"], kw_t)
        df.update(g)
        low = d["text"].lower()
        for term in g:
            if df[term] >= 2 and term.count(" ") >= 1:
                tf[term] += low.count(term)
    need = max(2, math.ceil(0.4 * n))
    cands = []
    for term, c in df.items():
        if c < need:
            continue
        toks = term.split()
        if len(toks) == 1 and (c < math.ceil(0.6 * n) or len(term) < 5):
            continue
        if set(_norm_tokens(term)) <= kw_t:
            continue
        cands.append((c, len(toks), tf[term], term))
    cands.sort(key=lambda x: (-x[0], -x[1], -x[2]))
    out = []
    for c, _l, _t, term in cands:
        if any(term in o[1] and abs(o[0] - c) <= 1 for o in out):   # already covered by a longer phrase with the same support
            continue
        out = [o for o in out if not (o[1] in term and abs(o[0] - c) <= 1)] + [(c, term)]
        if len(out) >= top * 2:
            break
    out.sort(key=lambda x: -x[0])
    return [{"term": t, "docs": c} for c, t in out[:top]]


def entity_candidates(docs, top=30):
    n = len(docs)
    df = collections.Counter(); first = {}
    for d in docs:
        found = set()
        for m in re.finditer(r"(?<![.!?]\s)(?<!^)\b((?:[A-Z][A-Za-z0-9&\-]+)(?:\s+(?:of|and|for|the)\s+[A-Z][A-Za-z0-9&\-]+|\s+[A-Z][A-Za-z0-9&\-]+){0,3})\b", d["text"]):
            e = m.group(1).strip()
            w = e.split()
            if w[0] in JUNK_ENTITY or (len(w) == 1 and (len(e) < 4 or e in JUNK_ENTITY)):
                continue
            found.add(e)
        for m in re.finditer(r"\b([A-Z]{2,6}[0-9]?)\b", d["text"]):
            a = m.group(1)
            if a not in JUNK_ENTITY and a not in {"USA", "FAQ", "PDF", "LLC", "INC", "AM", "PM", "CEO", "FAQS"}:
                found.add(a)
        df.update(found)
    need = 2 if n < 5 else math.ceil(0.3 * n)
    items = [(c, e) for e, c in df.items() if c >= need]
    items.sort(key=lambda x: (-x[0], -len(x[1])))
    return [{"entity": e, "docs": c} for c, e in items[:top]]


def outline_consensus(docs, top=16):
    clusters = []   # [tokens, raw Counter, doc set]
    for i, d in enumerate(docs):
        for lvl, tx in d["headings"]:
            if lvl == "h1":
                continue
            t = _norm_tokens(tx)
            if len(t) < 2:
                continue
            for c in clusters:
                if _jacc(c[0], t) >= 0.5:
                    c[1][tx] += 1; c[2].add(i); c[0] = list(set(c[0]) | set(t)) if len(c[0]) < 8 else c[0]; break
            else:
                clusters.append([t, collections.Counter({tx: 1}), {i}])
    clusters = [c for c in clusters if len(c[2]) >= 2]
    clusters.sort(key=lambda c: -len(c[2]))
    return [{"heading": c[1].most_common(1)[0][0], "docs": len(c[2]), "variants": [h for h, _ in c[1].most_common(3)]} for c in clusters[:top]]


def merge_paa(serps, top=14):
    items = []
    for s in serps:
        for p in s["paa"]:
            t = _norm_tokens(p["q"])
            for it in items:
                if _jacc(it["tokens"], t) >= 0.75:
                    it["count"] += 1; break
            else:
                items.append({"q": p["q"], "tokens": t, "count": 1, "answer_hint": p["a"][:220], "src": p["src_title"][:80]})
    items.sort(key=lambda x: -x["count"])
    for it in items:
        it.pop("tokens", None)
    return items[:top]


def intent_signals(main):
    titles = " ".join(o["title"].lower() for o in main["organic"])
    sig = {"cost/price": bool(re.search(r"\b(cost|price|pricing|how much|per square)\b", titles)), "how-to/guide": bool(re.search(r"\b(how to|guide|steps|tutorial|ideas)\b", titles)),
           "comparison": bool(re.search(r"\b(vs\.?|versus|compare|difference|best)\b", titles)), "local/service": bool(re.search(r"\b(near me|contractor|company|companies|services|in [a-z ]+, ?[a-z]{2})\b", titles)),
           "definition": bool(re.search(r"\b(what is|what are|definition|meaning)\b", titles))}
    return [k for k, v in sig.items() if v]


# ------------------------------------------------------------------ tool requests
def request_tool(project, keyword, why, tools=("KeywordTool", "KWFinder", "Semrush"), urls=()):
    data = json.load(open(REQUESTS_FILE, encoding="utf-8")) if os.path.exists(REQUESTS_FILE) else []
    data = [d for d in data if not (d["keyword"] == keyword and d["project"] == project and not d.get("done"))]
    data.append({"ts": dt.datetime.now().isoformat(timespec="seconds"), "project": project, "keyword": keyword, "why": why, "tools": list(tools), "open_pages_to_read": list(urls), "done": False})
    json.dump(data, open(REQUESTS_FILE, "w", encoding="utf-8"), indent=1)
    print(f"  [brief] NEEDS MANUAL RESEARCH -> check {' or '.join(tools[:2])} for '{keyword}': {why}" + (f" | pages the crawler could not read: {len(urls)}" if urls else ""), flush=True)


def pending():
    return [d for d in (json.load(open(REQUESTS_FILE, encoding="utf-8")) if os.path.exists(REQUESTS_FILE) else []) if not d.get("done")]


# ------------------------------------------------------------------ brief
BRIEF_SYSTEM = ("You are a senior SEO content strategist. You turn raw SERP and competitor-page analysis into a precise writing brief. You only use the data supplied; you never "
                "invent statistics, prices, studies or quotes; you never copy competitor wording. Output JSON only.")


def _llm_brief(keyword, data, project):
    sys.path.insert(0, HERE)
    import claude_cli
    if not claude_cli.available():
        return None
    compact = json.dumps(data, ensure_ascii=False)[:24000]
    prompt = f"""KEYWORD: {keyword}
SITE TYPE / BUSINESS: {project or 'general'} (write for this site's audience; local if a location is given)
RAW ANALYSIS (top-ranking pages today): {compact}

Produce the brief as JSON with exactly these keys:
{{"intent": "one sentence: what the searcher wants and which page type Google rewards",
 "angle": "one sentence: how our article should beat the current results (information gain)",
 "title_options": ["3 title ideas, <=60 chars, keyword near the start"],
 "target_body_words": integer (about 1.1x the median competitor length, between 1500 and 2600),
 "outline": [{{"h2": "question-style or topical heading", "h3": ["optional sub-headings"], "purpose": "what this block must answer", "evidence": "which competitors/PAA support it (short)"}}] (7-9 H2s, ordered by reader need; include the consensus topics AND at least 2 gap topics),
 "paa_to_answer": ["8-12 People-Also-Ask / searcher questions worth answering, deduped, in natural wording"],
 "entities": ["12-20 real entities/terms to name where they belong: standards, materials, tools, places, organizations, product types -- only ones supported by the data"],
 "lsi_terms": ["15-25 related phrases to weave in naturally"],
 "gaps": ["3-6 specific things the top pages miss or handle poorly"],
 "avoid": ["2-5 things to avoid (thin sections, claims that need verification, off-intent topics)"],
 "format_hints": "tables/lists/images competitors use that we should match or beat",
 "needs_more_data": "empty string, or one sentence saying what extra keyword data (volume, questions, related terms) would materially improve this brief"}}
Rules: prefer the real PAA questions as H2/H3 wording; keep the outline buildable by a contractor/expert without inventing facts; the brief must not contain statistics or prices."""
    text = claude_cli.complete(BRIEF_SYSTEM, prompt)
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0)) if m else None


def build_brief(keyword, related=None, *, project=None, location=None, max_related=3, top_n=6, llm=True, force=False):
    """Return the brief dict (cached 30 days per keyword+location)."""
    project = project or detect_project()
    prof = profile(project)
    loc = prof["location"] if location is None else location
    bkey = f"{project or 'x'}__{slug(keyword)}"
    bpath = os.path.join(BRIEFS, bkey + ".json")
    if not force and _fresh(bpath, BRIEF_TTL_DAYS):
        return json.load(open(bpath, encoding="utf-8"))
    main = serp(keyword, loc, force=force)
    rel = [r for r in (related or []) if r and r.lower() != keyword.lower()]
    if not rel:
        rel = [r for r in main["related"] if _jacc(_norm_tokens(r), _norm_tokens(keyword)) >= 0.34][:max_related]
    rel = rel[:max_related]
    rel_serps, cluster = [], []
    main_urls = {urlparse(o["link"]).netloc + urlparse(o["link"]).path.rstrip("/") for o in main["organic"]}
    for r in rel:
        try:
            s = serp(r, loc, force=force); rel_serps.append(s)
            shared = len(main_urls & {urlparse(o["link"]).netloc + urlparse(o["link"]).path.rstrip("/") for o in s["organic"]})
            cluster.append({"keyword": r, "shared_urls": shared, "verdict": "same intent - cover in this article" if shared >= 4 else "partly related - one section" if shared >= 2 else "different intent - separate article"})
        except SerpUnavailable as exc:
            print("  [brief] related SERP skipped:", exc)
    own = prof.get("domain", "")
    urls = [o["link"] for o in main["organic"] if own not in o["link"] and not any(b in o["link"] for b in SKIP_CRAWL)][:top_n]
    fetched = [fetch_page(u, force=force) for u in urls]
    docs = [d for d in fetched if d.get("ok") and d.get("words", 0) > 250]
    if len(docs) < 3:   # video/forum-heavy or bot-blocked SERP: look one page deeper (1 more credit)
        try:
            s2 = serp(keyword, loc, page=2, force=force)
            more = [o["link"] for o in s2["organic"] if own not in o["link"] and not any(b in o["link"] for b in SKIP_CRAWL) and o["link"] not in urls][:top_n]
            f2 = [fetch_page(u, force=force) for u in more]
            fetched += f2
            docs += [d for d in f2 if d.get("ok") and d.get("words", 0) > 250]
            docs = docs[:top_n]
        except SerpUnavailable:
            pass
    blocked = [d["url"] for d in fetched if not d.get("ok")]
    words = [d["words"] for d in docs]
    paa = merge_paa([main] + rel_serps)
    data = {"keyword": keyword, "location": loc, "intent_signals": intent_signals(main),
            "serp": [{"pos": o["pos"], "title": o["title"], "url": o["link"], "snippet": o["snippet"][:160]} for o in main["organic"]],
            "competitors_analysed": [{"url": d["url"], "words": d["words"], "tables": d["tables"], "lists": d["lists"], "faq_schema": d["faq_schema"],
                                      "h2_h3": [h[1] for h in d["headings"] if h[0] != "h1"][:22]} for d in docs],
            "median_words": int(statistics.median(words)) if words else 0, "paa": paa, "related_searches": main["related"][:12],
            "related_keywords_checked": cluster, "outline_consensus": outline_consensus(docs), "lsi_candidates": lsi_candidates(docs, keyword),
            "entity_candidates": entity_candidates(docs), "answer_box": {k: str(v)[:200] for k, v in (main.get("answer_box") or {}).items() if k in ("title", "snippet", "answer")}}
    data["blocked_or_unreadable_urls"] = blocked
    brief = {"keyword": keyword, "project": project, "location": loc, "built": dt.date.today().isoformat(), "median_words": data["median_words"],
             "competitors": len(docs), "data": data}
    llm_part = None
    if llm and docs:
        llm_part = _llm_brief(keyword, data, project)
    if llm_part:
        brief.update(llm_part)
    else:   # heuristic fallback (no Claude available / no competitor pages)
        brief.update({"intent": ", ".join(data["intent_signals"]) or "informational", "angle": "", "title_options": [],
                      "target_body_words": max(1500, min(2600, int(data["median_words"] * 1.1) or 1800)),
                      "outline": [{"h2": c["heading"], "h3": [], "purpose": "", "evidence": f"{c['docs']} competitors"} for c in data["outline_consensus"][:9]],
                      "paa_to_answer": [p["q"] for p in paa[:10]], "entities": [e["entity"] for e in data["entity_candidates"][:18]],
                      "lsi_terms": [t["term"] for t in data["lsi_candidates"][:22]], "gaps": [], "avoid": [], "format_hints": "", "needs_more_data": ""})
    thin = []
    if len(main["organic"]) < 5 or len(docs) < 2:
        thin.append("few competitor pages could be analysed")
    if len(paa) + len(main["related"]) < 6:
        thin.append("very few People-Also-Ask / related questions found")
    if thin and brief.get("needs_more_data"):   # the model's own suggestion is only escalated when the hard data is genuinely thin
        thin.append(brief["needs_more_data"])
    if thin and project:
        request_tool(project, keyword, "; ".join(thin)[:300], urls=blocked[:5])
    brief["needs_tool"] = thin
    json.dump(brief, open(bpath, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    open(os.path.join(BRIEFS, bkey + ".md"), "w", encoding="utf-8").write(brief_markdown(brief))
    return brief


def brief_markdown(b):
    L = [f"# Content brief: {b['keyword']}", f"*{b.get('project') or ''} | {b.get('location') or 'US'} | built {b['built']} | {b['competitors']} competitor pages analysed, median {b['median_words']} words*", "",
         f"**Intent:** {b.get('intent', '')}", f"**Angle:** {b.get('angle', '')}", f"**Target body length:** ~{b.get('target_body_words')} words", ""]
    if b.get("title_options"):
        L += ["**Title options:** " + " | ".join(b["title_options"]), ""]
    L += ["## Outline"]
    for o in b.get("outline", []):
        L.append(f"- **{o['h2']}**" + (f" ({'; '.join(o.get('h3', []))})" if o.get("h3") else "") + (f" -- {o.get('purpose', '')}" if o.get("purpose") else ""))
    L += ["", "## Questions to answer (PAA)"] + [f"- {q}" for q in b.get("paa_to_answer", [])]
    L += ["", "## Entities"] + [", ".join(b.get("entities", []))] + ["", "## LSI / related terms"] + [", ".join(b.get("lsi_terms", []))]
    L += ["", "## Gaps to exploit"] + [f"- {g}" for g in b.get("gaps", [])] + ["", "## Avoid"] + [f"- {g}" for g in b.get("avoid", [])]
    if b.get("data", {}).get("related_keywords_checked"):
        L += ["", "## Related keywords (SERP overlap)"] + [f"- {c['keyword']}: {c['verdict']} ({c['shared_urls']}/10 shared URLs)" for c in b["data"]["related_keywords_checked"]]
    if b.get("needs_tool"):
        L += ["", "## Needs manual keyword research", *[f"- {t}" for t in b["needs_tool"]]]
    return "\n".join(L)


def brief_block(keyword, related=None, *, project=None, max_chars=8000):
    """Text to append to a writer prompt. Returns '' when disabled or when nothing could be built (never raises except Claude-limit)."""
    if not enabled() or not keyword or len(str(keyword).split()) > 14:
        return ""
    try:
        b = build_brief(str(keyword).strip(), related, project=project)
    except SerpUnavailable as exc:
        print(f"  [brief] skipped ({exc})", flush=True)
        return ""
    except Exception as exc:  # noqa: BLE001
        sys.path.insert(0, HERE)
        try:
            import claude_cli
            if claude_cli.is_limit(exc) or exc.__class__.__name__ == "ClaudeLimitError":
                raise
        except ImportError:
            pass
        print(f"  [brief] skipped ({exc.__class__.__name__}: {str(exc)[:100]})", flush=True)
        return ""
    print(f"  [pipeline] 2/3 SERP brief (phase 0): {b['competitors']} competitor pages, {len(b.get('paa_to_answer', []))} PAA, {len(b.get('entities', []))} entities, "
          f"{len(b.get('lsi_terms', []))} LSI terms{' (needs manual research)' if b.get('needs_tool') else ''} -> writing", flush=True)
    out = [f"\n\nCONTENT BRIEF (from a live analysis of the Google results for \"{b['keyword']}\"{' in ' + b['location'] if b.get('location') else ''}: {b['competitors']} ranking pages studied, "
           f"median {b['median_words']} words). Use it to decide structure and coverage. Do NOT copy competitor wording and do NOT take numbers from it -- it contains no verified statistics.",
           f"- Search intent: {b.get('intent', '')}", f"- Angle to beat the current results: {b.get('angle', '')}",
           f"- Target body length: about {b.get('target_body_words')} words (the FAQ is extra)."]
    if b.get("outline"):
        out.append("- Outline to follow (phrase headings as natural searcher questions where it reads well; keep the order unless a clearly better flow exists):")
        for o in b["outline"]:
            out.append(f"    * {o['h2']}" + (f"  [sub-points: {'; '.join(o.get('h3', []))}]" if o.get("h3") else "") + (f" -- {o.get('purpose', '')}" if o.get("purpose") else ""))
    if b.get("paa_to_answer"):
        out.append("- People-Also-Ask questions to answer inside the outline (each in a self-contained block whose first sentence answers it):")
        out += [f"    * {q}" for q in b["paa_to_answer"]]
    if b.get("entities"):
        out.append("- Entities to name where they genuinely belong: " + ", ".join(b["entities"]))
    if b.get("lsi_terms"):
        out.append("- Related terms to weave in naturally (no stuffing): " + ", ".join(b["lsi_terms"]))
    if b.get("gaps"):
        out.append("- Gaps the top results leave (our information gain): " + " | ".join(b["gaps"]))
    if b.get("format_hints"):
        out.append(f"- Format: {b['format_hints']}")
    if b.get("avoid"):
        out.append("- Avoid: " + " | ".join(b["avoid"]))
    txt = "\n".join(out)
    while len(txt) > max_chars and len(out) > 6:   # drop the least important trailing lines whole, never cut mid-line
        out.pop(); txt = "\n".join(out)
    return txt


def coverage(body_html, brief):
    """Share of the brief's entities / LSI terms / PAA questions that a finished draft covers (0-1 each)."""
    t = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", body_html))).lower()
    toks = set(_norm_tokens(t))

    def frac(items, fuzzy=False):
        if not items:
            return None
        hit = 0
        for it in items:
            it_l = it.lower()
            if it_l in t or (fuzzy and len(_norm_tokens(it)) >= 3 and len(set(_norm_tokens(it)) & toks) / len(set(_norm_tokens(it))) >= 0.7):
                hit += 1
        return round(hit / len(items), 2)
    heads = " ".join(re.findall(r"(?is)<h[23][^>]*>(.*?)</h[23]>", body_html)).lower()
    paa = brief.get("paa_to_answer", [])
    paa_hit = sum(1 for q in paa if len(set(_norm_tokens(q)) & set(_norm_tokens(heads + " " + t[:0]))) / max(1, len(set(_norm_tokens(q)))) >= 0.5)
    return {"entities": frac(brief.get("entities", [])), "lsi": frac(brief.get("lsi_terms", []), True),
            "paa_in_headings": round(paa_hit / len(paa), 2) if paa else None, "words": len(t.split())}


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--pending" in a:
        for d in pending():
            print(f"[{d['project']}] {d['keyword']}: open {' / '.join(d['tools'])} -- {d['why']}")
        print(len(pending()), "open requests")
        sys.exit(0)
    if not a:
        print(__doc__); sys.exit(0)
    kw = a[0]
    rel = a[a.index("--related") + 1].split("|") if "--related" in a else None
    proj = a[a.index("--project") + 1] if "--project" in a else None
    b = build_brief(kw, rel, project=proj, llm="--no-llm" not in a, force="--force" in a)
    print(brief_markdown(b))
    print("\n--- prompt block chars:", len(brief_block(kw, rel, project=proj)))



