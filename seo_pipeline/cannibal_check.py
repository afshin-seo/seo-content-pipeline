"""Cannibalization test for new articles (stage 1 of the pipeline; English and Persian sites).

Before an article is written, its keyword is tested against EVERYTHING the site already has:
  * live + scheduled WordPress posts and pages (title / slug similarity)         -> duplicate / overlapping topic
    (non-WordPress sites: the XML sitemap is crawled instead)
  * Search Console (90 days, query x page)                                        -> which URL Google already shows for that query
  * the Google SERP for the keyword (SERP API via serp_brief.py)                  -> do any of OUR URLs already rank in the top 10?
                                                                                     + page types on page one: new page or edit ours (serp_decide.py)
  * the project's own queue (published / scheduled / earlier pending rows)
and the OWNER's page type decides the verdict: service / service-city / location / category / product pages OWN commercial queries
(contractor, company, near me, hire, service, delivery ...) - an article on such a keyword is blocked; an informational article that
supports a service page (pillar-cluster) is allowed unless the SAME head term already ranks on another article.

  check(project, keyword, title="", slug="")      -> {"verdict": "OK|WARN|BLOCK", "reasons": [...], "owner": {...}, "action": "..."}
  guard_or_raise(project, keyword, title="")       -> raises CannibalBlocked (a RuntimeError) on BLOCK
  screen_queue(project, apply=True, serp_limit=10) -> checks every pending queue row; blocked rows get Status "Blocked-Cannibal" (reason in cannibal_blocked.json)
  check_draft(project, keyword, body_html)         -> overlap of a finished draft with the closest existing page (advisory, logged)
CLI:  python cannibal_check.py check  --project example "keyword" ["title"]
      python cannibal_check.py screen --project example [--dry] [--all]       # --dry: report only; --all: also run SERP check on every row
      python cannibal_check.py audit  --project example                      # existing conflicts: queries where >=2 of our URLs compete
      python cannibal_check.py opportunities --project example [--serp N]    # queries that deserve their own page
      python cannibal_check.py refresh --project example                     # drop the inventory/GSC caches
      python cannibal_check.py allow  --project example "keyword"            # human override: never block this keyword again
Sites are configured in config/projects.json (see config/projects.example.json); credentials come from the site folder's .env.
Kill switch: env CANNIBAL_CHECK=0.  Overrides live in <project folder>/cannibal_override.json.
"""
import csv
import datetime as dt
import hashlib
import html as _html
import json
import os
import re
import shutil
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cannibal_cache")
os.makedirs(CACHE, exist_ok=True)
sys.path.insert(0, HERE)
import config as _config  # noqa: E402

DESK = _config.HOME   # project "dir" entries are relative to this folder (env SEO_PIPELINE_HOME)

# One entry per site, from config/projects.json:
#   dir, domain, queue {file, sheet, kw, title, slug, status} or null, pending (status values that mean "not written yet"),
#   serp (false for non-English sites), sitemap (non-WordPress sites), sitemap_rules [[regex, kind]], commercial_terms (regex),
#   brand (regex of the site's own brand queries), local_places [city/state names]
PROJECTS = _config.projects()
WP_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}   # WP Engine / Wordfence 403 a bare "Mozilla/5.0"
BLOCK_STATUS = "Blocked-Cannibal"
LANDING_STATUS = "Needs-Landing-Page"

STOP = set("a an the of to in for and or is are do does how what why when can i you my your it on with be at by from this that vs me should will which who guide complete explained "
           "ultimate best top 2025 2026 2027 tips ideas".split())
SYN = {"costs": "cost", "pricing": "cost", "price": "cost", "prices": "cost", "much": "", "contractors": "contractor", "companies": "company", "installation": "install",
       "installing": "install", "remodeling": "remodel", "renovation": "remodel", "renovations": "remodel", "additions": "addition", "build": "building", "built": "building"}
COMMERCIAL = re.compile(r"\b(contractors?|companies|company|near me|services?|hire|hiring|installer|installers|specialists?|firm|agency|agencies|dealers?|for sale|buy|shop|store|"
                        r"delivery|same[- ]day|florist|quote|estimate|free estimate|rental|stores?|showrooms?|boutiques?|outlets?)\b", re.I)
MONEY_KINDS = {"service", "location", "category", "product", "home"}
COMMERCIAL_EXTRA = {k: p["commercial_terms"] for k, p in PROJECTS.items() if p.get("commercial_terms")}   # the site's own money-intent words
_Q = re.compile(r"^(how|what|why|when|where|which|who|can|could|does|do|did|is|are|should|will|آیا|ایا|چرا|چگونه|چطور|چه|چند|کدام|کجا)\b|(چیست|چیه)\s*[؟?]?$", re.I)
# Persian: common function words, so overlap is measured on content words only
STOP_FA = set("و در به از که با برای این آن را تا یا هم نیز است هست بود شود می ها های ای یک بر چه چی کدام آیا چرا چگونه چطور چند چیست "
              "بهترین راهنمای راهنما کامل انتخاب نکات مهم".split())


def _is_commercial(project, kw):
    """Money-intent keyword: generic service/shop vocabulary + the project's own (commercial_terms in config, e.g. "brokers?|quotes?" for an insurance broker); question-form is informational."""
    kw = (kw or "").strip()
    if _Q.match(kw):
        return False
    return bool(COMMERCIAL.search(kw) or re.search(r"\b(brokers?|agents?|advisors?|consultants?|attorneys?|lawyers?|accountants?)\b", kw, re.I)
                or (COMMERCIAL_EXTRA.get(project) and re.search(r"\b(" + COMMERCIAL_EXTRA[project] + r")\b", kw, re.I)))


def intent_class(text):
    """'howto' (question / how-to wording), 'commercial' (service / shop wording) or 'topic'. 'how to store a rug' != 'rug store'."""
    t = (text or "").strip()
    if _Q.match(t):
        return "howto"
    return "commercial" if COMMERCIAL.search(t) else "topic"


def _adj(j, a, b):
    """Token overlap is halved when the two phrases have clearly different intents (question wording vs shop/service wording)."""
    ca, cb = intent_class(a), intent_class(b)
    return j * 0.5 if {ca, cb} == {"howto", "commercial"} else j


class CannibalBlocked(RuntimeError):
    def __init__(self, msg, verdict=None):
        super().__init__(msg)
        self.verdict = verdict


def enabled():
    return os.environ.get("CANNIBAL_CHECK", "1") != "0"


def _stem(t):
    t = SYN.get(t, t)
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


def toks(s):
    s = re.sub(r"&#?\w+;", " ", (s or "").lower())
    out = {_stem(t) for t in re.findall(r"[a-z0-9]+", s) if t not in STOP and len(t) > 1} - {""}
    if re.search(r"[؀-ۿ]", s):   # Persian words (English-only text is unaffected)
        fa = s.replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
        out |= {t for t in re.findall(r"[؀-ۿ]+", fa) if t not in STOP_FA and len(t) > 1}
    return out


def sim(a, b):
    if not a or not b:
        return 0.0, 0.0
    i = len(a & b)
    return i / len(a | b), i / min(len(a), len(b))


def _env(project):
    d = os.path.join(DESK, PROJECTS[project]["dir"])
    env = {}
    p = os.path.join(d, ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8", errors="ignore"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    cj = os.path.join(d, "config.json")
    if os.path.exists(cj):
        c = json.load(open(cj, encoding="utf-8"))
        env.setdefault("WP_URL", c.get("site_url", "")); env.setdefault("WP_USERNAME", c.get("wp_user", "")); env.setdefault("WP_APP_PASSWORD", c.get("wp_app_password", ""))
    # alternative variable names some sites use
    if env.get("SITE_URL"):
        env.setdefault("WP_URL", env["SITE_URL"])
    if env.get("WP_USER"):
        env.setdefault("WP_USERNAME", env["WP_USER"])
    if env.get("SEARCH_CONSOLE_PROPERTY"):
        env.setdefault("GSC_SITE_URL", env["SEARCH_CONSOLE_PROPERTY"])
    if env.get("GOOGLE_SERVICE_ACCOUNT_FILE"):
        env.setdefault("GSC_SERVICE_ACCOUNT_FILE", env["GOOGLE_SERVICE_ACCOUNT_FILE"])
    if not env.get("GSC_SERVICE_ACCOUNT_FILE"):   # a service-account json sitting in the project folder
        for f in os.listdir(d):
            if f.endswith(".json") and f != "config.json":
                try:
                    if json.load(open(os.path.join(d, f), encoding="utf-8")).get("type") == "service_account":
                        env["GSC_SERVICE_ACCOUNT_FILE"] = f; break
                except Exception:
                    pass
    return env, d


def _fresh(path, hours):
    return os.path.exists(path) and (time.time() - os.path.getmtime(path)) < hours * 3600


# ------------------------------------------------------------------ page kinds
def kind_of(url, wp_type=None, title=""):
    p = "/" + url.split("://", 1)[-1].split("/", 1)[-1].strip("/").lower() if "://" in url else url.lower()
    if p in ("/", "/home"):
        return "home"
    if re.search(r"/(product|shop|store)/", p):
        return "product"
    if re.search(r"/(product-category|category|collections?|product-tag)/", p):
        return "category"
    if re.search(r"/(location|locations|areas?-we-serve|service-areas?|cities|city)/", p):
        return "location"
    if re.search(r"/(services?|solutions?)(/|$)", p):
        return "service"
    if wp_type == "post":
        return "article"
    if wp_type == "page":
        slug = p.strip("/").split("/")[-1]
        if slug in ("about-us", "about", "contact-us", "contact", "blog", "login", "privacy-policy", "terms", "faq", "sitemap"):
            return "other"
        return "service"
    return "article" if p.count("/") <= 1 and len(p.strip("/").split("-")) >= 3 else "other"


# ------------------------------------------------------------------ inventory (sitemap crawl for non-WordPress sites, e.g. Webflow)
_DEFAULT_SITEMAP_RULES = [(r"/services?/", "service"), (r"/(about|contact|reviews|privacy-policy|terms)/?$", "other")]


def _sitemap_kind(project, url):
    """Page kind for a sitemap URL: the site's own sitemap_rules ([[regex, kind], ...] in config) first, then the defaults."""
    p = "/" + url.split("://", 1)[-1].split("/", 1)[-1].strip("/").lower() if "://" in url else url.lower()
    if p in ("/", ""):
        return "home"
    for rx, k in [tuple(r) for r in PROJECTS[project].get("sitemap_rules") or []] + _DEFAULT_SITEMAP_RULES:
        if re.search(rx, p):
            return k
    return "article"   # informational / pillar page


def _sitemap_inventory(project, cache_path):
    from bs4 import BeautifulSoup
    ua = WP_UA
    try:
        xml = requests.get(PROJECTS[project]["sitemap"], headers=ua, timeout=40).text
    except requests.RequestException:
        return []
    urls = re.findall(r"<loc>([^<]+)</loc>", xml)
    subs = [u for u in urls if u.endswith(".xml")]
    for s in subs[:10]:
        try:
            urls += re.findall(r"<loc>([^<]+)</loc>", requests.get(s, headers=ua, timeout=40).text)
        except requests.RequestException:
            pass
    items = []
    for i, u in enumerate([u for u in dict.fromkeys(urls) if not u.endswith(".xml")][:250]):
        try:
            r = requests.get(u, headers=ua, timeout=30)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "lxml")
            title = re.sub(r"\s+", " ", (soup.title.string or "") if soup.title else "").strip()
            for t in soup(["script", "style", "noscript", "nav", "footer", "header"]):
                t.decompose()
            heads = [re.sub(r"\s+", " ", h.get_text(" ")).strip() for h in soup.find_all("h2")][:30]
            items.append({"id": i, "type": "page", "status": "publish", "url": u, "slug": u.rstrip("/").rsplit("/", 1)[-1], "title": title or heads[:1] and heads[0] or u,
                          "kind": _sitemap_kind(project, u), "text": re.sub(r"\s+", " ", soup.get_text(" "))[:9000], "h2": heads})
        except requests.RequestException:
            continue
    if items:
        json.dump(items, open(cache_path, "w", encoding="utf-8"))
    return items


def _kind(project, url):
    """Page kind: the inventory's own classification when the URL is known (needed for Webflow/state pages), else URL patterns."""
    m = _inv_cache.get(project)
    if m is None:
        m = _inv_cache[project] = {_norm_url(x["url"]): x for x in inventory(project)}
    x = m.get(_norm_url(url))
    return x["kind"] if x else kind_of(url)


# ------------------------------------------------------------------ inventory (WordPress)
def inventory(project, force=False):
    path = os.path.join(CACHE, f"{project}_inventory.json")
    if not force and _fresh(path, 12):
        return json.load(open(path, encoding="utf-8"))
    env, _ = _env(project)
    base = env.get("WP_URL", "").rstrip("/")
    if PROJECTS[project].get("sitemap") or not base or not env.get("WP_USERNAME"):
        return _sitemap_inventory(project, path) if PROJECTS[project].get("sitemap") else []
    auth = (env.get("WP_USERNAME", ""), env.get("WP_APP_PASSWORD", ""))
    items = []
    for typ in ("posts", "pages"):
        pg, per = 1, 50
        while True:
            data = None
            for attempt in range(3):   # big pages can time out / print PHP notices before the JSON: retry with smaller pages, parse from the first '['
                try:
                    r = requests.get(f"{base}/wp-json/wp/v2/{typ}", auth=auth, headers=WP_UA,
                                     params={"per_page": per, "page": pg, "status": "publish,future", "context": "edit", "_fields": "id,slug,link,title,status,type,content"}, timeout=120)
                    if r.status_code == 400:   # past the last page
                        data = []; break
                    if r.status_code != 200:
                        per = max(10, per // 2); time.sleep(2); continue
                    txt = r.text
                    data = json.loads(txt[txt.find("["):])
                    break
                except (requests.RequestException, ValueError):
                    per = max(10, per // 2); time.sleep(2)
            if data is None:
                print(f"  [cannibal] {project}: could not read {typ} page {pg} from WordPress; inventory incomplete", flush=True)
                break
            for x in data:
                raw = (x.get("content") or {}).get("raw", "") or ""
                txt = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->|<[^>]+>|\[[^\]]+\]", " ", raw, flags=re.S)))
                heads = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"(?is)<h2[^>]*>(.*?)</h2>", raw)][:30]
                ttl = _html.unescape((x.get("title") or {}).get("raw") or (x.get("title") or {}).get("rendered") or "")
                items.append({"id": x["id"], "type": x["type"], "status": x["status"], "url": x["link"], "slug": x["slug"], "title": ttl, "kind": kind_of(x["link"], x["type"], ttl),
                              "text": txt[:9000], "h2": heads})
            if len(data) < per:
                break
            pg += 1
    if items:
        json.dump(items, open(path, "w", encoding="utf-8"))
    return items


# ------------------------------------------------------------------ Search Console
def gsc_rows(project, force=False, days=90):
    """[[query, page, impressions, clicks, position], ...] or None when the project has no Search Console access."""
    path = os.path.join(CACHE, f"{project}_gsc.json")
    if not force and _fresh(path, 24):
        return json.load(open(path, encoding="utf-8"))
    env, d = _env(project)
    site, sa = env.get("GSC_SITE_URL"), env.get("GSC_SERVICE_ACCOUNT_FILE")
    if not sa:
        return None
    sa_path = sa if os.path.isabs(sa) else os.path.join(d, sa)
    if not os.path.exists(sa_path):
        return None
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.service_account import Credentials
        cred = Credentials.from_service_account_file(sa_path, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
        cred.refresh(Request())
        if not site:   # property not configured: pick the one in the service account's list that matches the domain
            sl = requests.get("https://www.googleapis.com/webmasters/v3/sites", headers={"Authorization": f"Bearer {cred.token}"}, timeout=40).json().get("siteEntry", [])
            site = next((s["siteUrl"] for s in sl if PROJECTS[project]["domain"] in s["siteUrl"]), None)
            if not site:
                return None
        end = dt.date.today() - dt.timedelta(days=2)
        start = end - dt.timedelta(days=days)
        from urllib.parse import quote
        url = f"https://searchconsole.googleapis.com/webmasters/v3/sites/{quote(site, safe='')}/searchAnalytics/query"
        rows, off = [], 0
        while True:
            r = requests.post(url, headers={"Authorization": f"Bearer {cred.token}"}, timeout=90,
                              json={"startDate": str(start), "endDate": str(end), "dimensions": ["query", "page"], "rowLimit": 25000, "startRow": off})
            r.raise_for_status()
            part = r.json().get("rows", [])
            rows += [[x["keys"][0], x["keys"][1], x["impressions"], x["clicks"], round(x["position"], 1)] for x in part if x["impressions"] >= 3]
            if len(part) < 25000:
                break
            off += 25000
        json.dump(rows, open(path, "w", encoding="utf-8"))
        return rows
    except Exception as exc:  # noqa: BLE001
        print(f"  [cannibal] Search Console unavailable for {project}: {str(exc)[:100]}", flush=True)
        return None


# ------------------------------------------------------------------ queue
def _queue_rows(project):
    q = PROJECTS[project]["queue"]
    if not q:
        return [], None
    path = os.path.join(DESK, PROJECTS[project]["dir"], q["file"])
    if not os.path.exists(path):
        return [], path
    out = []
    if path.endswith(".csv"):
        rows = list(csv.DictReader(open(path, encoding="utf-8-sig", newline="")))
        for i, r in enumerate(rows):
            out.append({"i": i, "kw": (r.get(q["kw"]) or "").strip(), "title": (r.get(q.get("title") or "", "") or "").strip(), "slug": (r.get(q.get("slug") or "", "") or "").strip(),
                        "status": (r.get(q["status"]) or "").strip()})
    else:
        import openpyxl
        ws = openpyxl.load_workbook(path)[q["sheet"]]
        hdr = [str(c.value or "").strip() for c in ws[1]]
        col = {k: hdr.index(q[k]) + 1 for k in ("kw", "title", "slug", "status") if q.get(k) in hdr}
        for r in range(2, ws.max_row + 1):
            out.append({"i": r, "kw": str(ws.cell(r, col["kw"]).value or "").strip(), "title": str(ws.cell(r, col["title"]).value or "").strip() if "title" in col else "",
                        "slug": str(ws.cell(r, col["slug"]).value or "").strip() if "slug" in col else "", "status": str(ws.cell(r, col["status"]).value or "").strip()})
    return out, path


def _overrides(project):
    p = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_override.json")
    return {k.lower() for k in json.load(open(p, encoding="utf-8"))} if os.path.exists(p) else set()


def allow(project, keyword):
    p = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_override.json")
    cur = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else []
    if keyword.lower() not in [c.lower() for c in cur]:
        cur.append(keyword)
    json.dump(cur, open(p, "w", encoding="utf-8"), indent=1)


# ------------------------------------------------------------------ the check
def _serp_owner(project, keyword):
    try:
        import serp_brief as sb
        prof = sb.profile(project)
        s = sb.serp(keyword, prof.get("location", ""))
    except Exception:
        return []
    dom = PROJECTS[project]["domain"]
    return [{"pos": o["pos"], "url": o["link"], "title": o["title"]} for o in s["organic"] if dom in o["link"]]


FIT_TARGETED = 0.6        # share of the query's tokens found in the page's title+slug; below this the page ranks only incidentally
OPP_MIN_IMPRESSIONS = 40  # 90-day impressions that make an incidental query worth a dedicated page
_inv_cache = {}


def _norm_url(u):
    return u.split("#")[0].split("?")[0].rstrip("/")


def page_fit(project, url, query):
    """(fit, has_section): fit = share of the query's tokens present in the page's title + slug (is the page ABOUT the query?);
    has_section = the query's tokens all appear in one of the page's H2s (the page covers it as a sub-topic)."""
    qt = toks(query)
    if not qt:
        return 1.0, False
    m = _inv_cache.get(project)
    if m is None:
        m = _inv_cache[project] = {_norm_url(x["url"]): x for x in inventory(project)}
    x = m.get(_norm_url(url))
    if x:
        t = toks(x["title"]) | toks(x["slug"].replace("-", " "))
        h2 = any(qt <= toks(h) for h in x["h2"])
    else:
        t = toks(_norm_url(url).rsplit("/", 1)[-1].replace("-", " "))
        h2 = False
    return len(qt & t) / len(qt), h2


def serp_dedicated(project, query):
    """How many of the top-10 results are dedicated pages for the query (their title covers >=80% of its tokens)? None if SERP unavailable."""
    try:
        import serp_brief as sb
        s = sb.serp(query, sb.profile(project).get("location", ""))
    except Exception:
        return None
    qt = toks(query)
    return sum(1 for o in s["organic"] if qt and len(qt & toks(o["title"])) / len(qt) >= 0.8)


def _opportunity(out, incidental, keyword, commercial, use_serp, project, flag, from_serp=False):
    """A page of ours ranks for the query without being ABOUT it. If the query has real demand, a dedicated page is an opportunity (not a cannibalization)."""
    tot = sum(i["imp"] for i in incidental)
    best = min(incidental, key=lambda i: i["pos"])
    ded = serp_dedicated(project, keyword) if use_serp else None
    valuable = tot >= OPP_MIN_IMPRESSIONS or (from_serp and (ded or 0) >= 4)
    if not valuable:
        return
    weak = ded is not None and ded <= 1 and not from_serp      # Google answers this query with broader pages (like ours), not dedicated ones
    protect = weak or (best["pos"] <= 3 and tot >= 200 and (ded is None or ded < 3))
    strength = "strong" if (ded or 0) >= 3 else "moderate" if ded == 2 else "unverified (SERP not checked)" if ded is None else "weak"
    # page one decides new page vs edit - compare the ranking page TYPES with ours (serp_decide.py)
    dec = None
    if use_serp:
        try:
            import serp_decide
            dec = serp_decide.decide(project, keyword, best["page"], save=False)
        except Exception:
            dec = None
        if dec and dec["code"] == "NO_SERP":
            dec = None
    if dec:
        protect = dec["code"] in ("EDIT", "NO_PAGE", "BORDERLINE")
        weak = protect
        strength = {"NEW": "strong", "NEW_TYPE": "strong (different page type)"}.get(dec["code"], "weak")
    kind = "service / landing page (not a blog article)" if commercial else "article"
    plan = (f"Write the dedicated {kind} with this exact query as its primary keyword; add ONE internal link from {best['page']} to it (anchor: the query) and leave that page otherwise unchanged.")
    out["opportunity"] = {"query": keyword, "impressions_90d": tot, "best_position": best["pos"], "incidental_page": best["page"], "page_kind": best["kind"], "title_fit": best["fit"],
                          "page_has_section": best["has_section"], "dedicated_pages_in_top10": ded, "strength": strength, "suggested_page": kind, "plan": plan,
                          "serp_decision": {"code": dec["code"], "verdict": dec["verdict"]} if dec else None}
    if protect:
        why = (f"page one says: {dec['verdict']}" if dec else
               f"Google answers this query with broader pages like ours (only {ded}/10 dedicated pages)" if weak else
               f"the page already ranks #{best['pos']} with {tot} impressions")
        flag("WARN", f"{best['page']} ranks for '{best['q']}' ({tot} impressions, position {best['pos']}) without being about it, but {why}; a new page could split the traffic or add little",
             {"url": best["page"], "kind": best["kind"]},
             "Prefer adding/expanding a focused section (with its own H2 and a direct answer) on the existing page; write a new page only if the search intent clearly differs.")
        out["opportunity"]["protect"] = True
    else:
        out["reasons"].append(f"OPPORTUNITY ({strength}): '{best['q']}' gets {tot} impressions (best position {best['pos']}) on {best['kind']} {best['page']}, whose title/URL is not about it "
                              f"(fit {best['fit']}); {ded if ded is not None else '?'}/10 top results are dedicated pages -> a dedicated {kind} is justified")
        out["action"] = out["action"] or plan


def check(project, keyword, title="", slug="", *, exclude_urls=(), use_serp=True, queue=None):
    kt = toks(keyword)
    out = {"verdict": "OK", "reasons": [], "owner": None, "action": "", "keyword": keyword, "checked": []}
    if not enabled() or not kt:
        return out
    if keyword.strip().lower() in _overrides(project):
        out["reasons"].append("human override (cannibal_override.json)")
        return out
    commercial = _is_commercial(project, keyword)   # "how to choose a contractor" is informational
    use_serp = use_serp and PROJECTS[project].get("serp", True)   # off for non-English sites (the SERP lookup is US / English)
    level = {"OK": 0, "WARN": 1, "BLOCK": 2}

    def flag(lv, msg, owner=None, action=""):
        if level[lv] > level[out["verdict"]]:
            out["verdict"] = lv
            out["owner"] = owner or out["owner"]
            out["action"] = action or out["action"]
        out["reasons"].append(f"{lv}: {msg}")

    # 1. title / slug similarity against live + scheduled pages and posts
    for x in inventory(project):
        if x["url"] in exclude_urls or x["status"] not in ("publish", "future"):
            continue
        srcs = (x["title"],) if x["kind"] in MONEY_KINDS else (x["title"], x["slug"].replace("-", " "))   # nested slugs ("home-remodeling" under /location/golden/) say nothing about the topic
        best = max(((_adj(sim(kt, toks(t))[0], keyword, t), sim(kt, toks(t))[1]) for t in srcs if t), default=(0, 0))
        j, c = best
        lab = f"{x['kind']} {x['url']} ({x['status']})"
        if j >= 0.8 and x["kind"] in MONEY_KINDS and not commercial:
            flag("WARN", f"very close to {lab}: '{x['title'][:70]}'", x, "Informational angle only; link to that page and do not target its commercial terms.")
        elif j >= 0.8:
            flag("BLOCK", f"duplicates {lab}: '{x['title'][:70]}'", x, "Update/expand that page instead of writing a new one.")
        elif j >= 0.6 or (c >= 1.0 and len(kt) >= 3 and j >= 0.5):
            if x["kind"] in MONEY_KINDS and (commercial or c >= 1.0 and j >= 0.6):
                flag("BLOCK" if commercial else "WARN", f"overlaps money page {lab}: '{x['title'][:70]}'", x,
                     "That page owns this keyword: add the content there (or choose an informational long-tail) and link to it.")
            else:
                flag("WARN", f"overlaps {lab}: '{x['title'][:70]}' (similarity {j:.2f})", x, "Differentiate the angle or merge into that article.")
    # 2. the project's own queue (published / scheduled / earlier pending rows)
    rows = queue if queue is not None else _queue_rows(project)[0]
    for r in rows:
        if not r["kw"] or r["kw"].strip().lower() == keyword.strip().lower() and r.get("self"):
            continue
        st = r["status"].lower()
        if not (st.startswith(("published", "scheduled")) or r.get("earlier")):
            continue
        j0, c = sim(kt, toks(r["kw"]))
        j = _adj(j0, keyword, r["kw"])
        if j >= 0.8 and r["kw"].strip().lower() != keyword.strip().lower():
            flag("BLOCK", f"duplicate of queue row '{r['kw']}' ({r['status']})", None, "Merge the two keywords into one article.")
        elif j >= 0.6 and r["kw"].strip().lower() != keyword.strip().lower():
            flag("WARN", f"overlaps queue row '{r['kw']}' ({r['status']}, similarity {j:.2f})", None, "Give the two articles clearly different angles.")
    # 3. Search Console: which URL does Google already show for this query?
    g = gsc_rows(project)
    if g:
        owners = {}
        for q, page, imp, clk, pos in g:
            if page in exclude_urls:
                continue
            j, c = sim(kt, toks(q))
            if _adj(j, keyword, q) >= 0.8:
                o = owners.setdefault(page, {"imp": 0, "best_pos": 999, "q": q, "jq": j})
                o["imp"] += imp
                if pos < o["best_pos"]:
                    o["best_pos"], o["q"], o["jq"] = pos, q, max(j, o["jq"])
        incidental = []
        for page, o in sorted(owners.items(), key=lambda kv: -kv[1]["imp"])[:3]:
            if o["imp"] < 25 or o["best_pos"] > 40:
                continue
            kd = _kind(project, page)
            lab = f"{kd} {page} (GSC: {o['imp']} impressions on '{o['q']}', best position {o['best_pos']})"
            fit, in_h2 = page_fit(project, page, o["q"])
            if fit < FIT_TARGETED:   # the page's title/slug is NOT about this query: it only ranks for it incidentally -> not an owner, maybe an opportunity
                incidental.append({"page": page, "kind": kd, "imp": o["imp"], "pos": o["best_pos"], "q": o["q"], "fit": round(fit, 2), "has_section": in_h2})
                continue
            if kd in MONEY_KINDS:
                if commercial:
                    flag("BLOCK", f"commercial keyword already owned by {lab}", {"url": page, "kind": kd}, "Strengthen that page instead; do not publish a competing article.")
                elif o["jq"] >= 0.9 and o["best_pos"] <= 10:
                    flag("WARN", f"the exact head term already ranks on {lab}; an article may compete", {"url": page, "kind": kd}, "Target a long-tail/informational angle and link to the money page.")
            else:
                if o["jq"] >= 0.75 and o["imp"] >= 50:
                    flag("BLOCK", f"an article already ranks for this query: {lab}", {"url": page, "kind": kd}, "Update/expand that article instead.")
                else:
                    flag("WARN", f"another article already shows for similar queries: {lab}", {"url": page, "kind": kd}, "Differentiate the angle.")
        if incidental:
            _opportunity(out, incidental, keyword, commercial, use_serp, project, flag)
    # 4. live SERP: do our own URLs already rank for the exact keyword?
    if use_serp:
        for own in _serp_owner(project, keyword):
            if own["url"] in exclude_urls or own["pos"] > 10:
                continue
            kd = _kind(project, own["url"])
            fit, in_h2 = page_fit(project, own["url"], keyword)
            if fit < FIT_TARGETED:   # ranks, but the page is about something else -> same opportunity logic
                if not out.get("opportunity"):
                    _opportunity(out, [{"page": own["url"], "kind": kd, "imp": 0, "pos": own["pos"], "q": keyword, "fit": round(fit, 2), "has_section": in_h2}],
                                 keyword, commercial, use_serp, project, flag, from_serp=True)
                continue
            if kd in MONEY_KINDS and commercial:
                flag("BLOCK", f"our {kd} page {own['url']} already ranks #{own['pos']} on Google for this keyword", own, "That page owns the keyword; improve it instead.")
            elif kd not in MONEY_KINDS:
                flag("BLOCK" if own["pos"] <= 5 else "WARN", f"our article {own['url']} already ranks #{own['pos']} on Google for this keyword", own, "Update that article instead of writing a new one.")
    out["checked"] = ["pages/posts", "queue", "search-console" if g else "search-console: not connected", "serp" if use_serp else "serp: skipped"]
    # readability: fold the many service-city / location matches into one line per verdict level, keep at most 8 reasons
    folded, loc = [], {}
    for r_ in out["reasons"]:
        m = re.match(r"(BLOCK|WARN): overlaps money page location (\S+)", r_)
        if m:
            loc.setdefault(m.group(1), []).append(m.group(2))
        else:
            folded.append(r_)
    for lv, urls in loc.items():
        folded.insert(0, f"{lv}: overlaps {len(urls)} service-city/location page(s), e.g. {urls[0]}")
    out["reasons"] = folded[:8]
    return out


_EXISTING = ("published", "scheduled", "exported", "draft", "merged", "superseded", "page", "on")


def preflight(project, keyword, title="", slug="", *, exclude_urls=(), mark=True):
    """PIPELINE STEP 1 of 3 for a NEW article: cannibalization check -> (OK) -> SERP brief (phase 0) -> write.
    Called at the top of each writer's generate_article. Skips articles that already exist (a rewrite of a published/scheduled row).
    BLOCK -> marks the queue row 'Blocked-Cannibal' and raises CannibalBlocked; a commercial opportunity -> marks it 'Needs-Landing-Page' and raises; WARN/OPPORTUNITY(article) -> printed, then proceeds."""
    if not enabled() or project not in PROJECTS or not keyword:
        return None
    rows, path = _queue_rows(project) if PROJECTS[project]["queue"] else ([], None)
    mine = [r for r in rows if r["kw"].strip().lower() == keyword.strip().lower()]
    if mine and not any(r["status"].strip().lower() in PROJECTS[project]["pending"] for r in mine):
        print(f"  [pipeline] 1/3 cannibal check: skipped ('{keyword}' already exists as {mine[0]['status'] or 'a row'} - rewrite)", flush=True)
        return {"verdict": "SKIP"}
    res = check(project, keyword, title, slug, exclude_urls=exclude_urls, queue=[r for r in rows if r not in mine])
    opp = res.get("opportunity") or {}
    landing = bool(opp) and "landing" in opp.get("suggested_page", "") and not opp.get("protect")
    if res["verdict"] == "BLOCK" or landing:
        status = BLOCK_STATUS if res["verdict"] == "BLOCK" else LANDING_STATUS
        if mark and path and mine:
            _mark(project, path, [(mine[0], res)], status=status)
            side = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_blocked.json")
            data = json.load(open(side, encoding="utf-8")) if os.path.exists(side) else {}
            data[keyword] = {"when": dt.date.today().isoformat(), "status": status, "reasons": res["reasons"][:4], "action": res["action"] or opp.get("plan", "")}
            json.dump(data, open(side, "w", encoding="utf-8"), indent=1)
        why = next((x for x in res["reasons"] if x.startswith(("BLOCK", "OPPORTUNITY"))), res["reasons"][0] if res["reasons"] else "")
        print(f"  [pipeline] 1/3 cannibal check: {'BLOCK' if status == BLOCK_STATUS else 'NEEDS LANDING PAGE'} -> not written ({why[:160]})", flush=True)
        raise CannibalBlocked(f"CANNIBAL CHECK: '{keyword}' {status}: {why[:200]} | {res['action'] or opp.get('plan', '')}", res)
    note = f" - {res['verdict']}: {res['reasons'][0][:140]}" if res["verdict"] != "OK" and res["reasons"] else ""
    print(f"  [pipeline] 1/3 cannibal check: OK{note} -> 2/3 SERP brief -> 3/3 write", flush=True)
    return res


def guard_or_raise(project, keyword, title="", slug="", **kw):
    res = check(project, keyword, title, slug, **kw)
    if res["verdict"] == "BLOCK":
        raise CannibalBlocked(f"CANNIBAL CHECK: '{keyword}' -> {res['reasons'][0] if res['reasons'] else ''} | {res['action']}", res)
    return res


# ------------------------------------------------------------------ queue screening
def screen_queue(project, apply=True, serp_limit=10, verbose=True):
    """Check every pending row; blocked rows get Status 'Blocked-Cannibal' (backup + reasons file). Returns the list of results."""
    if not enabled() or project not in PROJECTS or not PROJECTS[project]["queue"]:
        return []
    rows, path = _queue_rows(project)
    if not rows:
        return []
    pend = PROJECTS[project]["pending"]
    results, blocked = [], []
    earlier = []
    n_serp = 0
    for r in rows:
        if r["status"].strip().lower() not in pend or not r["kw"]:
            continue
        use_serp = n_serp < serp_limit
        n_serp += 1
        res = check(project, r["kw"], r["title"], r["slug"], use_serp=use_serp, queue=rows + earlier)
        # earlier pending rows count as competitors for later ones
        earlier.append({"kw": r["kw"], "status": "pending", "earlier": True})
        results.append((r, res))
        if res["verdict"] == "BLOCK":
            blocked.append((r, res))
    opps = [(r, res["opportunity"]) for r, res in results if res.get("opportunity")]
    if opps:
        side_o = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_opportunities.json")
        json.dump({r["kw"]: o for r, o in opps}, open(side_o, "w", encoding="utf-8"), indent=1)
    if verbose:
        warn = [x for x in results if x[1]["verdict"] == "WARN"]
        print(f"  [cannibal] {project}: {len(results)} pending keywords checked -> {len(blocked)} BLOCK, {len(warn)} WARN, {len(opps)} OPPORTUNITY (incidental ranking -> dedicated page justified)", flush=True)
        for r, o in opps[:8]:
            print(f"     OPPORTUNITY '{r['kw']}': {o['impressions_90d']} impr, pos {o['best_position']} on {o['incidental_page']} (not about it) -> {o['suggested_page']}", flush=True)
        for r, res in blocked:
            top = next((x for x in res["reasons"] if x.startswith("BLOCK")), res["reasons"][0])
            print(f"     BLOCK '{r['kw']}': {top[7:190]}", flush=True)
    if blocked and apply:
        _mark(project, path, blocked)
    # commercial opportunities are LANDING/SERVICE pages, not blog articles: take them out of the article queue (status "Needs-Landing-Page") so the writer does not publish them as articles
    reroute = [(r, res) for r, res in results if res.get("opportunity") and "landing" in res["opportunity"]["suggested_page"] and res["verdict"] != "BLOCK" and not res["opportunity"].get("protect")]
    if reroute and apply:
        _mark(project, path, reroute, status=LANDING_STATUS)
    if verbose and reroute:
        print(f"     {len(reroute)} commercial keyword(s) moved to status '{LANDING_STATUS}' (they need a service/landing page, not an article): " + ", ".join(r["kw"] for r, _ in reroute[:6]), flush=True)
    side = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_blocked.json")
    data = json.load(open(side, encoding="utf-8")) if os.path.exists(side) else {}
    for r, res in blocked:
        data[r["kw"]] = {"when": dt.date.today().isoformat(), "reasons": res["reasons"][:4], "action": res["action"], "owner": (res["owner"] or {}).get("url")}
    if blocked and apply:
        json.dump(data, open(side, "w", encoding="utf-8"), indent=1)
    return results


def _mark(project, path, blocked, status=None):
    status = status or BLOCK_STATUS
    q = PROJECTS[project]["queue"]
    shutil.copy2(path, path + ".bak_before_cannibal")
    idx = {r["i"] for r, _ in blocked}
    if path.endswith(".csv"):
        rows = list(csv.DictReader(open(path, encoding="utf-8-sig", newline="")))
        fields = list(rows[0].keys())
        for i in idx:
            rows[i][q["status"]] = status
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader(); w.writerows(rows)
    else:
        import openpyxl
        wb = openpyxl.load_workbook(path)
        ws = wb[q["sheet"]]
        hdr = [str(c.value or "").strip() for c in ws[1]]
        sc = hdr.index(q["status"]) + 1
        for i in idx:
            ws.cell(i, sc).value = status
        wb.save(path)


# ------------------------------------------------------------------ draft check (advisory)
def _sh(t, n=5):
    w = re.findall(r"[a-z0-9']+", t.lower())
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def check_draft(project, keyword, body_html, exclude_urls=()):
    """Overlap of a finished draft with the closest existing page: BLOCK >= 0.35 shingle containment, WARN >= 0.20 (or many identical H2s)."""
    if not enabled():
        return {"verdict": "OK"}
    txt = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->|<[^>]+>", " ", body_html, flags=re.S)))
    sd = _sh(txt)
    dh = [toks(h) for h in re.findall(r"(?is)<h2[^>]*>(.*?)</h2>", body_html)]
    best = {"verdict": "OK", "overlap": 0.0, "page": None, "same_h2": 0.0}
    for x in inventory(project):
        if x["url"] in exclude_urls or x["status"] not in ("publish", "future") or len(x["text"].split()) < 200:
            continue
        si = _sh(x["text"])
        ov = len(sd & si) / max(1, min(len(sd), len(si)))
        xh = [toks(h) for h in x["h2"]]
        same = (sum(1 for a in dh if any(sim(a, b)[0] >= 0.6 for b in xh)) / len(dh)) if dh and xh else 0.0
        if ov > best["overlap"]:
            best.update(overlap=round(ov, 2), page=x["url"], same_h2=round(same, 2))
    # calibration (2026-11-04): sibling articles of one site overlap <= 0.07, near-duplicate city pages 0.33, a copy 1.0
    best["verdict"] = "BLOCK" if best["overlap"] >= 0.25 else "WARN" if best["overlap"] >= 0.12 or best["same_h2"] >= 0.6 else "OK"
    if best["verdict"] != "OK":
        side = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_flags.json")
        data = json.load(open(side, encoding="utf-8")) if os.path.exists(side) else []
        data.append({"when": dt.datetime.now().isoformat(timespec="seconds"), "keyword": keyword, **best})
        json.dump(data[-200:], open(side, "w", encoding="utf-8"), indent=1)
    return best


# ------------------------------------------------------------------ audit of EXISTING conflicts
def audit(project, top=30):
    g = gsc_rows(project)
    if not g:
        print("no Search Console data for", project); return []
    inv = {x["url"]: x for x in inventory(project)}
    byq = {}
    for q, page, imp, clk, pos in g:
        byq.setdefault(q, []).append((page, imp, pos))
    conflicts = []
    for q, lst in byq.items():
        lst = [x for x in lst if x[1] >= 15]
        if len({p for p, _, _ in lst}) < 2:
            continue
        lst.sort(key=lambda x: -x[1])
        tot = sum(x[1] for x in lst)
        conflicts.append((tot, q, lst))
    conflicts.sort(reverse=True)
    out = []
    for tot, q, lst in conflicts[:top]:
        kinds = [_kind(project, p) for p, _, _ in lst]
        mixed = any(k in MONEY_KINDS for k in kinds) and any(k not in MONEY_KINDS for k in kinds)
        print(f"{tot:5d} impr | '{q}' | {'ARTICLE vs MONEY PAGE' if mixed else 'same-type pages compete'}")
        for p, imp, pos in lst[:4]:
            print(f"        {_kind(project, p):9s} pos {pos:5.1f} {imp:5d} imp  {p}")
        out.append({"query": q, "impressions": tot, "mixed": mixed, "pages": [{"url": p, "imp": i, "pos": ps} for p, i, ps in lst[:4]]})
    return out


# local queries ("plumber <city>") -> landing-page candidates; places come from every site's "local_places" in config
_PLACES = sorted({p.strip().lower() for v in PROJECTS.values() for p in (v.get("local_places") or []) if p.strip()}, key=len, reverse=True)
CITY_RX = re.compile(r"\b(" + "|".join(re.escape(p) for p in _PLACES) + r")\b", re.I) if _PLACES else re.compile(r"(?!x)x")
BRANDS = {k: p["brand"] for k, p in PROJECTS.items() if p.get("brand")}   # the site's own brand-name queries are skipped


def find_opportunities(project, min_imp=OPP_MIN_IMPRESSIONS, top=30, serp_top=0):
    """Mine Search Console for queries that earn impressions on a page that is NOT about them (title/URL fit < 0.6), have real demand, and are not covered by a
    dedicated page or queue row -> candidates for a new dedicated page. Writes <project>\\cannibal_opportunities.csv."""
    g = gsc_rows(project)
    if not g:
        print("no Search Console data for", project); return []
    inv = inventory(project)
    inv_t = [(x, toks(x["title"]) | toks(x["slug"].replace("-", " "))) for x in inv if x["status"] in ("publish", "future")]
    qrows, _ = _queue_rows(project)
    qtok = [(r["kw"], toks(r["kw"]), r["status"]) for r in qrows if r["kw"]]
    brand = re.compile(BRANDS.get(project, r"$^"), re.I)
    ign_p = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_ignore.txt")   # one substring per line: off-business queries to skip
    ignore = [l.strip().lower() for l in open(ign_p, encoding="utf-8")] if os.path.exists(ign_p) else []
    ignore = [i for i in ignore if i and not i.startswith("#")]
    byq = {}
    for q, page, imp, clk, pos in g:   # word-order / punctuation variants ("austin, tx plumber" = "plumber austin tx") count as one query
        d = byq.setdefault(frozenset(toks(q)), {"imp": 0, "best": (0, page, pos), "q": q, "qimp": 0})
        d["imp"] += imp
        if imp > d["qimp"]:
            d["q"], d["qimp"] = q, imp
        if imp > d["best"][0]:
            d["best"] = (imp, page, pos)
    byq = {v["q"]: v for v in byq.values()}
    out = []
    for q, d in byq.items():
        qt = toks(q)
        if d["imp"] < min_imp or len(qt) < 2 or brand.search(q) or any(i in q.lower() for i in ignore):
            continue
        _, page, pos = d["best"]
        if pos < 3.5 or pos > 45:
            continue
        fit, in_h2 = page_fit(project, page, q)
        if fit >= FIT_TARGETED:
            continue
        covered = next((x["url"] for x, t in inv_t if x["url"] != page and len(qt & t) / len(qt) >= 0.5), None)   # another page's title already covers half+ of the query
        queued = next((f"{k} ({s or 'pending'})" for k, t, s in qtok if len(qt & t) / len(qt) >= 0.8), None)
        if covered:
            continue
        com = _is_commercial(project, q)
        local = bool(CITY_RX.search(q))
        out.append({"query": q, "impressions_90d": d["imp"], "position": round(pos, 1), "ranking_page": page, "page_kind": _kind(project, page), "title_fit": round(fit, 2),
                    "page_has_section": in_h2, "in_queue": queued or "",
                    "suggested_page": "city/service landing page" if (com or local) else "article", "dedicated_in_top10": "", "serp_decision": ""})
    out.sort(key=lambda r: -r["impressions_90d"])
    out = out[:top]
    for r in out[:serp_top]:
        r["dedicated_in_top10"] = serp_dedicated(project, r["query"])
        try:
            import serp_decide
            d = serp_decide.decide(project, r["query"], r["ranking_page"])
            r["serp_decision"] = f"{d['code']}: {d['verdict']}"
        except Exception as exc:
            r["serp_decision"] = f"error: {exc}"[:120]
    p = os.path.join(DESK, PROJECTS[project]["dir"], "cannibal_opportunities.csv")
    with open(p, "w", encoding="utf-8-sig", newline="") as f:
        if out:
            w = csv.DictWriter(f, fieldnames=list(out[0].keys())); w.writeheader(); w.writerows(out)
    for r in out:
        print(f"{r['impressions_90d']:5d} impr | pos {r['position']:5.1f} | {r['query'][:48]:48s} | ranks on {r['page_kind']:8s} {r['ranking_page'][-58:]} (fit {r['title_fit']}) "
              f"-> {r['suggested_page']}{'  [in queue: ' + r['in_queue'] + ']' if r['in_queue'] else ''}{'  [has section]' if r['page_has_section'] else ''}")
    print(f"-> {len(out)} candidates saved to {p}")
    return out


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        print(__doc__); sys.exit(0)
    cmd = a[0]
    proj = a[a.index("--project") + 1] if "--project" in a else None
    rest = [x for i, x in enumerate(a[1:], 1) if not x.startswith("--") and (i == 0 or a[i - 1] != "--project")]
    if proj not in PROJECTS:
        print("unknown --project; choose from", ", ".join(PROJECTS)); sys.exit(1)
    if cmd == "check":
        r = check(proj, rest[0], rest[1] if len(rest) > 1 else "")
        print(json.dumps({k: v for k, v in r.items() if k != "owner"} | {"owner": (r["owner"] or {}).get("url") if isinstance(r["owner"], dict) else r["owner"]}, indent=1, ensure_ascii=False))
    elif cmd == "screen":
        screen_queue(proj, apply="--dry" not in a, serp_limit=9999 if "--all" in a else 10)
    elif cmd == "audit":
        audit(proj)
    elif cmd == "opportunities":
        find_opportunities(proj, serp_top=int(a[a.index("--serp") + 1]) if "--serp" in a else 0)
    elif cmd == "refresh":
        for f in (f"{proj}_inventory.json", f"{proj}_gsc.json"):
            try:
                os.remove(os.path.join(CACHE, f))
            except OSError:
                pass
        print("caches cleared")
    elif cmd == "allow":
        allow(proj, rest[0]); print("override saved")


