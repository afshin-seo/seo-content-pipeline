"""Pre-publish content QA gate (stage 4 of the pipeline). The rubric is adapted from the free RomeoSEO `seo-content-qa`
Claude skill (MIT licence) - credit to its authors; see the README.

Scores a finished article body out of 40 in 8 areas, applies the critical-fail rules, and (if it fails) asks the model for targeted fixes
(max 2 rounds, links/headings kept) before re-scoring. Used by wrapping each writer's generate_article:

    # last lines of writer_agent.py
    from seo_pipeline import content_qa
    generate_article = content_qa.wrap(generate_article, "example")

The wrapper accepts the writer's tuple result (title, html, ...) and returns the same shape with the (possibly improved) html.
A body that still FAILS after the fix rounds raises ContentQAFailed (a RuntimeError): the caller's normal error handling then skips that
item, so a failing article is never scheduled/published. Every verdict is appended to seo_pipeline/content_qa_log.jsonl (git-ignored).
Kill switch: CONTENT_QA=0.   Soft mode (log only, never raise): CONTENT_QA_SOFT=1.   Model override: CONTENT_QA_MODEL.
Standalone check of an existing article:  python content_qa.py <project> "<keyword>" <path-to-html-file>
"""
import functools
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config as _config  # noqa: E402
LOG = os.path.join(HERE, "content_qa_log.jsonl")
PASS_SCORE = 30   # skill default is 32, but the scorer is noisy +-2 around all-4s; critical fails and 'no area below 3' remain the real gate
MAX_FIX_ROUNDS = 2

AREAS = ["intent", "structure", "voice", "seo", "accuracy", "sources", "links_schema", "readiness"]

# Business profile per site (what counts as an invented fact, which voice is allowed, verified facts that are NOT invented).
# Loaded from config/qa_profiles.json (see config/qa_profiles.example.json); "default" is used for any site without one.
PROFILES = {"default": "A business website. No invented statistics, studies, awards, testimonials, prices or competitor facts."}
PROFILES.update(_config.qa_profiles())

SYSTEM = ("You are a strict pre-publish SEO content QA reviewer. Judge ONLY what is in the draft; do not invent facts yourself. "
          "Output ONLY one JSON object, no prose, no code fence.")

RUBRIC = """Score each area 0-5 (total 40):
1 intent: matches search intent/page type for the keyword; core answer given fast; no drift into generic coverage.
2 structure: answer-first opening, scannable H2/H3, useful FAQ if present, content type fits the SERP.
3 voice: plain readable prose, varied rhythm, specific examples/numbers/tradeoffs; NOT generic AI filler (powerful, robust, seamless, cutting-edge, unlock, delve, game-changing), no repeated identical section patterns, no filler intro/conclusion.
4 seo: primary keyword natural in title/H1 and early, no stuffing, sensible internal links, accurate meta-style title.
5 accuracy: every fact/number is either generic-safe, a standard published value with source/conditions, or hedged; NO invented testimonials, review counts, awards, client names, benchmarks, studies, specific statistics, or code-section numbers; claims match the business profile.
6 sources: competitor/third-party claims sourced or softened; named external tools/standards linked where natural; nothing defamatory.
7 links_schema: internal/external links present and plausible (no placeholders like href="#" or example.com), images have alt text if present, any FAQ markup matches visible FAQ.
8 readiness: clean HTML (no broken tags, no leftover instructions/preambles/markdown fences, no 'TITLE:' lines), nothing that breaks layout.

Critical fails (list each that applies, else empty): wrong_intent; invented_fact (testimonial/review/award/client/statistic/study/code section/price stated as exact fact without basis); competitor_claim_unsupported; ai_prose_dominates; regulated_claim_unsupported (medical/legal/financial/engineering-certainty guarantees); broken_markup_or_leftovers; first_person_violation (only if the profile forbids first person).
PASS = no critical fail AND total >= 30 AND no area below 3."""


LANG = {k: p.get("lang", "en") for k, p in _config.projects().items()}   # "fa" -> Persian review notes
FA_NOTE = ("\nLANGUAGE: the draft is PERSIAN (Farsi, RTL). Judge voice by Persian norms: flag Persian filler / AI-isms such as «در دنیای امروز، لازم به ذکر است، قابل ذکر است، بدون شک، "
           "در پایان باید گفت، به طور خلاصه، در عصر حاضر، نقش حیاتی، در قلب، چشم‌انداز، همه‌جانبه، گام مهمی، بی‌نظیر، تحول‌آفرین». Keep a natural, simple, conversational Persian. "
           "Write every 'fix' in Persian (quote the exact Persian phrase). The 'critical'/'areas'/'notes' keys stay in English.")


class ContentQAFailed(RuntimeError):
    pass


def _lang_note(project):
    return FA_NOTE if LANG.get(project) == "fa" else ""


def enabled():
    return os.environ.get("CONTENT_QA", "1") not in ("0", "false", "off", "")


def _complete(system, prompt):
    import claude_cli
    m = os.environ.get("CONTENT_QA_MODEL") or None
    return claude_cli.complete(system, prompt, model=m) if m else claude_cli.complete(system, prompt)


def _json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    return json.loads(t[i:j + 1])


def score(project, keyword, title, html):
    """Return a normalized verdict dict: status PASS/FAIL, total, areas{}, critical[], fixes[]."""
    prof = PROFILES.get(project, PROFILES["default"])
    body = html if len(html) <= 70000 else html[:70000]
    prompt = (f"BUSINESS PROFILE & RULES: {prof}{_lang_note(project)}\nTARGET KEYWORD: {keyword}\nTITLE: {title}\n\n{RUBRIC}\n\n"
              'Return JSON: {"areas":{"intent":0-5,"structure":0-5,"voice":0-5,"seo":0-5,"accuracy":0-5,"sources":0-5,"links_schema":0-5,"readiness":0-5},'
              '"critical":["code",...],"fixes":["specific section-level fix, quoting the exact offending phrase and what to replace it with",...],"notes":"one sentence"}\n\n'
              "DRAFT HTML:\n" + body)
    raw = _complete(SYSTEM, prompt)
    j = _json(raw)
    areas = {k: int(max(0, min(5, float(j.get("areas", {}).get(k, 0))))) for k in AREAS}
    total = sum(areas.values())
    crit = [str(c) for c in (j.get("critical") or []) if c]
    fails = bool(crit) or total < PASS_SCORE or min(areas.values()) < 3
    return {"status": "FAIL" if fails else "PASS", "total": total, "areas": areas, "critical": crit,
            "fixes": [str(x) for x in (j.get("fixes") or [])][:12], "notes": str(j.get("notes", ""))[:300]}


def _safe_revision(old, new):
    hr = lambda s: sorted(re.findall(r'href="([^"]+)"', s))
    if hr(old) != hr(new):
        return False
    if len(new) < 0.7 * len(old) or len(new) > 1.5 * len(old):
        return False
    if len(re.findall(r"<h2", new)) < len(re.findall(r"<h2", old)) - 1:
        return False
    return True


def _fix(project, keyword, html, verdict):
    prof = PROFILES.get(project, PROFILES["default"])
    prompt = (f"BUSINESS PROFILE & RULES: {prof}{_lang_note(project)}\nTARGET KEYWORD: {keyword}\n\n"
              "Fix ONLY these QA problems in the article HTML below. Required fixes:\n- " + "\n- ".join(verdict["fixes"] or ["improve the weakest areas"]) +
              (f"\nCritical fails to remove: {', '.join(verdict['critical'])}. Remove or soften any unsupported specific claim instead of inventing a source." if verdict["critical"] else "") +
              "\n\nKeep EXACTLY: every <a> link (same URL and anchor text), all CTA banners, heading order and topics, the table/list data, and the overall length. "
              "Do not add new facts. Output ONLY the revised HTML body (no commentary, no code fence).\n\nARTICLE HTML:\n" + html)
    out = _complete("You are an editor applying targeted fixes. Output only HTML.", prompt).strip()
    return re.sub(r"^```(?:html)?|```$", "", out, flags=re.M).strip()


def _log(project, keyword, title, rounds, final):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "project": project, "keyword": keyword, "title": title,
                                "rounds": rounds, "status": final["status"], "total": final["total"], "areas": final["areas"],
                                "critical": final["critical"], "notes": final["notes"]}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def qa_pass(project, keyword, title, html):
    """Score -> fix (<=2 rounds) -> re-score. Returns (html, verdict). Never raises for model/parse errors (returns verdict None)."""
    try:
        best_html, v = html, score(project, keyword, title, html)
    except Exception as exc:
        if exc.__class__.__name__ == "ClaudeLimitError":
            raise
        print(f"    [content-qa] skipped ({str(exc)[:90]})")
        return html, None
    rounds = 0
    print(f"    [content-qa] {v['status']} {v['total']}/40 critical={v['critical']}")
    while v["status"] == "FAIL" and rounds < MAX_FIX_ROUNDS:
        rounds += 1
        try:
            new = _fix(project, keyword, best_html, v)
            if not _safe_revision(best_html, new):
                print(f"    [content-qa] fix round {rounds} dropped links/content - discarded")
                break
            v2 = score(project, keyword, title, new)
        except Exception as exc:
            if exc.__class__.__name__ == "ClaudeLimitError":
                raise
            print(f"    [content-qa] fix round {rounds} failed ({str(exc)[:90]})")
            break
        print(f"    [content-qa] round {rounds}: {v['total']} -> {v2['total']} {v2['status']} critical={v2['critical']}")
        if (v2["status"] == "PASS") or (not v2["critical"] and v2["total"] >= v["total"]) or (len(v2["critical"]) < len(v["critical"])):
            best_html, v = new, v2
    _log(project, keyword, title, rounds, v)
    return best_html, v


def review_body(project, keyword, title, body):
    """For draft / human-review flows (e.g. Word drafts a human editor reviews): QA + targeted fixes, but NEVER raises on FAIL.
    Returns (body, verdict_or_None, problems) where problems is a list of Persian/English strings to append to the caller's own problem list."""
    if not enabled():
        return body, None, []
    new, v = qa_pass(project, keyword, title, body)
    probs = []
    if v and v["status"] == "FAIL":
        probs.append(f"کنترل کیفیت QA رد شد ({v['total']}/40): " + (", ".join(v["critical"]) or "امتیاز پایین") + " | " + "؛ ".join(v["fixes"][:3]))
    return new, v, probs


def _keyword_of(args, kwargs, title):
    if args and isinstance(args[0], str):
        return args[0]
    for src in (args[0] if args and isinstance(args[0], dict) else {}, kwargs.get("row") if isinstance(kwargs.get("row"), dict) else {}):
        for k in ("Keyword", "keyword", "Primary Keyword", "Target Keyword", "Primary keyword"):
            if src.get(k):
                return str(src[k])
    return kwargs.get("keyword") or title or ""


def wrap(fn, project):
    @functools.wraps(fn)
    def inner(*a, **k):
        res = fn(*a, **k)
        if not enabled() or not isinstance(res, tuple) or len(res) < 2 or not isinstance(res[1], str):
            return res
        title, html = res[0], res[1]
        kw = _keyword_of(a, k, title)
        new_html, v = qa_pass(project, kw, title, html)
        if v and v["status"] == "FAIL" and os.environ.get("CONTENT_QA_SOFT", "0") not in ("1", "true"):
            raise ContentQAFailed(f"[{project}] '{kw}' failed content QA: {v['total']}/40, critical={v['critical']}, fixes={v['fixes'][:3]}")
        return (title, new_html) + tuple(res[2:])
    inner.__wrapped_by_content_qa__ = True
    return inner


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)
    proj, kw, path = sys.argv[1], sys.argv[2], sys.argv[3]
    h = open(path, encoding="utf-8").read()
    v = score(proj, kw, "", h)
    print(json.dumps(v, indent=1, ensure_ascii=False))


