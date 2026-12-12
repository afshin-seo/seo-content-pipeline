"""One command for the pre-writing pipeline of a NEW article (for sites without a writer agent, and for any ad-hoc article):

    python -m seo_pipeline.pipeline --project example "keyword" ["working title"] [--related "kw2|kw3"] [--force]

  1/3  cannibalization check (cannibal_check.preflight)  -> BLOCK / needs-landing-page stops here, nothing else runs
  2/3  SERP brief / phase 0 (serp_brief.build_brief)     -> outline, PAA, entities, LSI, gaps (saved to seo_pipeline/briefs/<project>__<keyword>.md)
  3/3  prints the brief path: write the article from it + the 7 rules in SEMANTIC_WRITING_STANDARD.md, then run semantic_seo_rules.validate()
Exit code: 0 = proceed, 2 = blocked by the cannibal check, 3 = needs a landing/service page instead of an article.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cannibal_check as cc  # noqa: E402
import serp_brief as sb  # noqa: E402


def main(a):
    if "--project" not in a:
        print(__doc__); return 1
    proj = a[a.index("--project") + 1]
    rest = [x for i, x in enumerate(a) if not x.startswith("--") and (i == 0 or a[i - 1] not in ("--project", "--related"))]
    if not rest:
        print(__doc__); return 1
    kw, title = rest[0], (rest[1] if len(rest) > 1 else "")
    related = a[a.index("--related") + 1].split("|") if "--related" in a else None
    try:
        res = cc.preflight(proj, kw, title, mark=False)
    except cc.CannibalBlocked as exc:
        print("\nSTOP:", exc)
        return 3 if "Landing" in str(exc) else 2
    if res and res.get("reasons"):
        for r in res["reasons"][:6]:
            print("  -", r)
    if res and res.get("opportunity"):
        print("  opportunity:", res["opportunity"].get("plan"))
    b = sb.build_brief(kw, related, project=proj if proj in sb.PROFILES else None, force="--force" in a)
    print(f"  [pipeline] 2/3 SERP brief (phase 0): {b['competitors']} competitor pages, {len(b.get('paa_to_answer', []))} PAA, {len(b.get('entities', []))} entities, {len(b.get('lsi_terms', []))} LSI terms")
    print(f"  [pipeline] 3/3 write from: {os.path.join(sb.BRIEFS, (proj + '__' + sb.slug(kw)) + '.md')}")
    if b.get("needs_tool"):
        print("  NOTE: thin data -> ask the user to open KeywordTool / KWFinder / Semrush:", "; ".join(b["needs_tool"])[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
