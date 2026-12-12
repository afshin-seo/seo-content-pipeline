# -*- coding: utf-8 -*-
"""New page, or edit the page we already have?

Search the keyword on Google (SERP API via serp_brief.serp), look at page one and compare it with our page:
  * page one is made of the SAME kind of page as ours (e.g. company home pages / broad service pages / city hubs) -> EDIT our page
  * the ranking sites built a SEPARATE page for exactly this query                                              -> NEW dedicated page
  * page one is directories, marketplaces, job or listing sites                                                  -> not our intent, no new page
  * our page is about the query, but Google ranks a different page type (service pages vs our article)           -> build the right page type

  decide(project, keyword, our_url=None) -> dict(verdict, code, reasons, results=[...], ours={...})   code: EDIT | NEW | NEW_TYPE | BORDERLINE | NO_PAGE | NO_SERP
CLI:  python serp_decide.py --project example "water heater replacement austin" ["kw 2" ...] [--url https://...] [--file keywords.txt]
A keyword without SERP data (no SERPER_API_KEY, or the API failed) is reported as NO_SERP.
"""
import collections
import json
import os
import re
import sys
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cannibal_check as cc  # noqa: E402
import serp_brief as sb      # noqa: E402

OUT_DIR = os.path.join(HERE, "serp_cache", "decisions")
os.makedirs(OUT_DIR, exist_ok=True)

NOT_OURS = {   # result kinds that are not a page a business site competes with
    "directory": ("yelp.", "houzz.", "angi.", "angieslist.", "homeadvisor.", "thumbtack.", "bbb.org", "nextdoor.", "porch.com", "buildzoom.", "homeguide.", "expertise.com",
                  "threebestrated.", "bark.com", "networx.", "yellowpages.", "mapquest.", "manta.com", "chamberofcommerce.", "superpages.", "birdeye.", "trustpilot.", "upcity.",
                  "clutch.co", "designrush.", "sortlist.", "goodfirms.", "tripadvisor.", "opentable.", "doordash.", "ubereats.", "grubhub.", "weddingwire.", "theknot.", "zocdoc.",
                  "healthgrades.", "vitals.com", "avvo.", "justia.", "findlaw.", "lawyers.com", "martindale.", "realself.", "thumbtack", "fixr.com", "homelight.", "modernize.com", "downtobid.", "constructconnect.", "bluebook."),
    "jobs / real estate": ("zillow.", "realtor.com", "redfin.", "trulia.", "homes.com", "apartments.com", "loopnet.", "indeed.", "glassdoor.", "ziprecruiter.", "simplyhired.", "monster.com"),
    "forum / video / social": ("reddit.", "quora.", "youtube.", "tiktok.", "pinterest.", "facebook.", "instagram.", "linkedin.", "x.com", "twitter.", "medium.com"),
    "retailer": ("amazon.", "homedepot.", "lowes.", "walmart.", "menards.", "ebay.", "etsy.", "wayfair.", "target.com", "costco."),
    "reference": ("wikipedia.", "britannica.", "merriam-webster.", "dictionary."),
}
ARTICLE_RX = re.compile(r"/(blog|news|articles?|guides?|resources?|learn|insights|tips|library|knowledge|journal|magazine)/|/20\d\d/\d\d/")
ARTICLE_SLUG = re.compile(r"(^|-)(how|what|why|when|which|guide|tips|ideas|vs|versus|cost|costs|price|prices|pricing|much|explained|ways|steps|benefits|pros|cons|mistakes|signs|checklist)(-|$)")
SERVICE_RX = re.compile(r"/(services?|solutions?|what-we-do|our-work|residential|commercial)(/|$)")
GOV = re.compile(r"\.(gov|edu|us)$|\.gov\.|\.state\.")


def _host_match(host, p):
    if p.endswith("."):                       # "yelp." -> yelp.com, yelp.ca, m.yelp.com
        return host.startswith(p) or ("." + p) in host
    if "." in p:                              # full domain: exact or sub-domain only
        return host == p or host.endswith("." + p)
    return p in host


def _site_kind(host):
    for k, pats in NOT_OURS.items():
        if any(_host_match(host, p) for p in pats):
            return k
    return "government / education" if GOV.search(host) else None


def page_kind(url, title=""):
    """home | location | service | article | category | other  (+ the NOT_OURS kinds)."""
    u = urlparse(url)
    host = u.netloc.lower().removeprefix("www.")
    nk = _site_kind(host)
    if nk:
        return nk
    path = u.path.lower().rstrip("/")
    if path in ("", "/index.html", "/home", "/en", "/en-us"):
        return "home"
    seg = [s for s in path.split("/") if s]
    last = seg[-1] if seg else ""
    if re.search(r"/(product-category|category|collections?|tags?)/", path + "/"):
        return "category"
    if ARTICLE_RX.search(path + "/") or (ARTICLE_SLUG.search(last) and len(last.split("-")) >= 3):
        return "article"
    if re.search(r"/(locations?|areas?-we-serve|service-areas?|cities|city|near-me)(/|$)", path) or cc.CITY_RX.search(last.replace("-", " ")):
        return "location" if not SERVICE_RX.search(path + "/") else "service"
    if SERVICE_RX.search(path + "/") or any(re.search(r"(^|-)services?($|-)", s) for s in seg) or re.search(r"(contractor|company|companies|services?|repair|installation|remodel|builder|construction|agency|consult)", last):
        return "service"
    if re.search(r"\b(how|what|why|guide|tips|ideas|cost|vs)\b", (title or "").lower()):
        return "article"
    if re.search(r"^(about|about-us|contact|contact-us|privacy|privacy-policy|terms|careers|team|our-team|reviews|testimonials|gallery|portfolio|projects)$", last):
        return "other"
    return "service" if len(seg) <= 3 else "other"


def _loose(tokens):
    out = set()
    for w in tokens:
        for suf in ("ing", "ed", "es", "s"):
            if len(w) > len(suf) + 3 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        out.add(w)
    return out


def _core_tokens(q):
    """Query tokens without city / state words: 'water heater installer austin' -> {water, heater, installer}."""
    return _loose(cc.toks(cc.CITY_RX.sub(" ", q)) or cc.toks(q))


def _fit(query, title, url):
    qt = _core_tokens(query)
    if not qt:
        return 0.0
    slug = urlparse(url).path.replace("/", " ").replace("-", " ")
    return len(qt & _loose(cc.toks(title) | cc.toks(slug))) / len(qt)


def about_query(query, title, url):
    """Is this page built for exactly this query?  >= 80% of the query's core tokens in its title + URL slug."""
    fit = _fit(query, title, url)
    return fit >= 0.8, round(fit, 2)


def _our_page(project, keyword, our_url):
    dom = cc.PROJECTS[project]["domain"]
    if our_url:
        return our_url
    g = cc.gsc_rows(project) or []
    kt = cc.toks(keyword)
    best = collections.Counter()
    for q, page, imp, clk, pos in g:
        if cc.sim(kt, cc.toks(q))[0] >= 0.8 and dom in page:
            best[page] += imp
    if best:
        return best.most_common(1)[0][0]
    inv = [x for x in cc.inventory(project) if x["status"] == "publish"]
    scored = sorted(((cc.page_fit(project, x["url"], keyword)[0], x["url"]) for x in inv), reverse=True)
    return scored[0][1] if scored and scored[0][0] >= 0.5 else None


MONEY = {"home", "service", "location"}


def _best_own(project, keyword, kinds):
    """Our published page of one of these kinds that is most about the keyword (title/URL fit, +0.5 when one of its H2s covers
    two thirds of the keyword - e.g. a drywall service page with a 'Texture repair' section), or None."""
    best = None
    qt = _core_tokens(keyword)
    for x in cc.inventory(project):
        if x["status"] != "publish" or x["kind"] not in kinds:
            continue
        f = _fit(keyword, x["title"], x["url"])
        if qt and any(len(qt & _loose(cc.toks(h))) / len(qt) >= 0.66 for h in x.get("h2", [])):
            f += 0.5
        if f >= cc.FIT_TARGETED and (best is None or f > best[0]):
            best = (f, x)
    return {"url": best[1]["url"], "kind": best[1]["kind"], "fit": round(best[0], 2)} if best else None


def decide(project, keyword, our_url=None, save=True):
    prof = sb.profile(project)
    res = {"keyword": keyword, "project": project, "code": "NO_SERP", "verdict": "", "reasons": [], "results": [], "ours": None}
    try:
        s = sb.serp(keyword, prof.get("location", ""))
    except sb.SerpUnavailable as exc:
        res["verdict"] = "SERP not checked (no SERP data available)"
        res["reasons"].append(str(exc))
        return res
    dom = cc.PROJECTS[project]["domain"]
    rows = []
    for o in s["organic"][:10]:
        k = page_kind(o["link"], o["title"])
        ded, fit = about_query(keyword, o["title"], o["link"])
        rows.append({"pos": o["pos"], "domain": urlparse(o["link"]).netloc.removeprefix("www."), "kind": k, "about_query": ded, "fit": fit,
                     "ours": dom in o["link"], "title": o["title"][:90], "url": o["link"]})
    res["results"] = rows
    ou = _our_page(project, keyword, our_url)
    if ou:
        _, osec = cc.page_fit(project, ou, keyword)
        inv = {cc._norm_url(x["url"]): x for x in cc.inventory(project)}
        ofit = _fit(keyword, (inv.get(cc._norm_url(ou)) or {}).get("title", ""), ou)
        res["ours"] = {"url": ou, "kind": cc._kind(project, ou), "about_query": ofit >= cc.FIT_TARGETED, "fit": round(ofit, 2), "has_section": osec,
                       "rank": next((r["pos"] for r in rows if r["ours"]), None)}
    biz = [r for r in rows if r["kind"] in ("home", "location", "service", "article", "category", "other") and not r["ours"]]
    other = collections.Counter(r["kind"] for r in rows if r not in biz and not r["ours"])
    ded = [r for r in biz if r["about_query"]]
    kinds = collections.Counter(r["kind"] for r in biz)
    ded_kinds = collections.Counter(r["kind"] for r in ded)
    main_kind = kinds.most_common(1)[0][0] if kinds else None
    ded_kind = ded_kinds.most_common(1)[0][0] if ded_kinds else None
    R = res["reasons"]
    R.append(f"page one: {len(biz)} business pages ({', '.join(f'{v} {k}' for k, v in kinds.most_common())})"
             + (f"; plus {', '.join(f'{v} {k}' for k, v in other.most_common())}" if other else ""))
    R.append(f"{len(ded)} of the business pages are built for exactly this query" + (f" (mostly {ded_kind} pages)" if ded else ""))
    o = res["ours"]
    if o:
        R.append(f"our page: {o['kind']} {o['url']} - {'about this query' if o['about_query'] else 'NOT about this query'} (fit {o['fit']})"
                 + (f", ranks #{o['rank']}" if o["rank"] else ", not on page one") + (", already has a section on it" if o["has_section"] else ""))
    page_word = {"article": "article", "service": "service page", "location": "city / location page", "home": "home page", "category": "category page", "product": "product page"}
    mix = ", ".join(f"{page_word.get(k, k)}s" for k, _ in kinds.most_common(2))
    # what TYPE of page does Google reward: business landing pages (home / service / city) or articles?
    nb = max(1, len(biz))
    serp_type = ("money" if sum(kinds[k] for k in MONEY) / nb >= 0.6 else "article" if kinds["article"] / nb >= 0.6 else "mixed")
    build_word = {"money": "service / landing page" + (" (city page)" if cc.CITY_RX.search(keyword) else ""), "article": "article"}.get(
        serp_type, page_word.get(ded_kind if ded_kind != "home" else "service", "page"))
    our_type = ("money" if o and o["kind"] in MONEY | {"category", "product"} else "article" if o and o["kind"] == "article" else None)
    if len(biz) <= 3:
        res["code"], res["verdict"] = "NO_PAGE", ("No new page: Google answers this query mostly with " + ", ".join(k for k, _ in other.most_common(3)) + " results, not business pages"
                                                  + (f"; keep our {page_word.get(o['kind'], o['kind'])} as it is (low priority)." if o else "."))
    elif o and o["about_query"] and serp_type != "mixed" and our_type and our_type != serp_type:
        alt = _best_own(project, keyword, MONEY | {"category", "product"} if serp_type == "money" else {"article"})
        if alt:
            res["code"], res["verdict"] = "EDIT", (f"Wrong page type: Google ranks {mix} for this query, ours is a {page_word.get(o['kind'], o['kind'])}. "
                                                   f"Target it with our {page_word.get(alt['kind'], alt['kind'])} {alt['url']} instead (strengthen that page; link the {page_word.get(o['kind'], o['kind'])} to it).")
            res["target"] = alt["url"]
        else:
            res["code"], res["verdict"] = "NEW_TYPE", (f"Our page is about this query but it is a {page_word.get(o['kind'], o['kind'])}; Google ranks {mix} for it "
                                                      f"-> build a dedicated {build_word} and link it from ours.")
    elif o and o["about_query"]:
        res["code"], res["verdict"] = "EDIT", (f"Edit and strengthen our {page_word.get(o['kind'], o['kind'])}: page one is the same kind of page ({mix})"
                                               + (", and competitors rank with dedicated pages just like ours." if len(ded) >= 3 else ", not separate pages built for this query."))
    elif len(ded) >= 4:
        res["code"], res["verdict"] = "NEW", (f"Build a NEW dedicated {build_word}: {len(ded)} of the ranking business pages were made for exactly this query"
                                              + (f", while ours ({page_word.get(o['kind'], o['kind'])}) only covers it in passing." if o else ", and we have no page about it."))
    elif main_kind in ("home", "service", "location") and len(ded) <= 2:
        res["code"], res["verdict"] = "EDIT", (f"No new page: Google ranks broader {page_word.get(main_kind, main_kind)}s for this query, not dedicated ones"
                                               + (f" -> strengthen our {o['kind']} page (focused section, title/H2 wording)." if o else " -> strengthen our closest broad page."))
    else:
        res["code"], res["verdict"] = "BORDERLINE", (f"Mixed page one ({len(ded)} dedicated pages): add a focused section to "
                                                     + (f"our {o['kind']} page" if o else "the closest page") + " first; build a dedicated page if it does not move in 4-6 weeks.")
    if s.get("source") == "unlocalised" and cc.CITY_RX.search(keyword):
        R.append("note: these results are not localised and show no map pack")
    if save:
        json.dump(res, open(os.path.join(OUT_DIR, f"{project}__{sb.slug(keyword)}.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    return res


def show(res):
    print(f"\n=== {res['keyword']}  ->  {res['code']}")
    print("   " + res["verdict"])
    for r in res["reasons"]:
        print("   - " + r)
    for r in res["results"]:
        print(f"     {r['pos']:>2}. {r['kind'][:12]:12s} {'DEDICATED' if r['about_query'] else '         '} {'<- OURS' if r['ours'] else '':7s} {r['domain'][:32]:32s} {r['title'][:60]}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--project" not in a:
        print(__doc__); sys.exit(0)
    proj = a[a.index("--project") + 1]
    url = a[a.index("--url") + 1] if "--url" in a else None
    kws = [x for i, x in enumerate(a) if not x.startswith("--") and a[i - 1] not in ("--project", "--url", "--file")] if a else []
    if "--file" in a:
        kws += [l.strip() for l in open(a[a.index("--file") + 1], encoding="utf-8-sig") if l.strip()]
    missing = 0
    for k in kws:
        r = decide(proj, k, url)
        show(r)
        missing += r["code"] == "NO_SERP"
    if missing:
        print(f"\n{missing} keyword(s) had no SERP data: set SERPER_API_KEY and run again")
