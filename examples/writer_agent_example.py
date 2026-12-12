"""Minimal writer agent showing the whole pipeline for ONE new article. It prints the HTML; it never publishes.

    python examples/writer_agent_example.py --project example "how long does a water heater last"
    python examples/writer_agent_example.py --project example "keyword" --dry      # stages 1-2 only, no article

Stages
  1. cannibal_check.preflight   -> BLOCK / needs-landing-page stops here (exit 2 / 3)
  2. serp_brief.brief_block     -> what already ranks: outline, questions, entities, gaps (skipped without SERPER_API_KEY)
  3. write with semantic rules  -> Claude writes; semantic_seo_rules.validate() scores it; one corrective rewrite below 80
  4. content_qa.wrap            -> 40-point QA, up to 2 fix rounds; a draft that still fails raises ContentQAFailed (exit 4)

A real agent replaces print() with a CMS call (e.g. WordPress REST: POST /wp-json/wp/v2/posts, status "future").
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from seo_pipeline import cannibal_check, claude_cli, content_qa, semantic_seo_rules as ssr, serp_brief  # noqa: E402

WRITER_SYSTEM = "You are a senior subject-matter writer. You write precise, publish-ready SEO articles as raw HTML."

PROMPT = """Write a complete, original article for the keyword "{keyword}".
Aim for 1,200-1,800 words. Start with one plain intro paragraph (no heading). Use H2/H3 headings phrased as real questions,
one comparison <table>, at least two "Item: value" lists, and finish with <h2>Frequently Asked Questions</h2> (4 Q&A pairs).
Never invent statistics, studies, prices or reviews.
{brief}{fan}
Return EXACTLY:
TITLE: <title with the keyword>
---BODY---
<article html>"""


def _parse(raw):
    head, _, body = raw.partition("---BODY---")
    m = re.search(r"^TITLE:\s*(.+)$", head, re.M)
    return (m.group(1).strip() if m else ""), body.strip()


def generate_article(keyword, project):
    """Stages 2 + 3. Returns (title, html)."""
    try:
        brief = serp_brief.brief_block(keyword, project=project)
    except Exception as exc:  # noqa: BLE001 - the brief is optional; a missing SERP key only means a thinner prompt
        if isinstance(exc, claude_cli.ClaudeLimitError):
            raise
        brief = ""
    prompt = PROMPT.format(keyword=keyword, brief=brief, fan=ssr.fan_prompt(keyword))
    system = WRITER_SYSTEM + ssr.SYSTEM_BLOCK
    title, body = _parse(claude_cli.complete(system, prompt))
    rep = ssr.validate(body, keyword)
    print(f"  [semantic] {rep['score']}/100 {rep['problems']}", file=sys.stderr)
    if rep["problems"] and rep["score"] < 80:   # one corrective rewrite with the exact problems listed
        t2, b2 = _parse(claude_cli.complete(system, prompt + "\n\n" + ssr.revision_notes(rep)))
        rep2 = ssr.validate(b2, keyword)
        print(f"  [semantic] after revision: {rep2['score']}/100", file=sys.stderr)
        if b2 and rep2["score"] > rep["score"]:
            title, body = t2 or title, b2
    return title, body


def main(argv):
    if "--project" not in argv:
        print(__doc__)
        return 1
    project = argv[argv.index("--project") + 1]
    words = [a for i, a in enumerate(argv) if not a.startswith("--") and argv[i - 1] != "--project"]
    if not words:
        print(__doc__)
        return 1
    keyword = words[0]

    # Stage 1 - cannibalization pre-flight
    try:
        cannibal_check.preflight(project, keyword, mark=False)
    except cannibal_check.CannibalBlocked as exc:
        print("STOP:", exc, file=sys.stderr)
        return 3 if "Landing" in str(exc) else 2
    if "--dry" in argv:
        print(serp_brief.brief_block(keyword, project=project) or "(no SERP data: set SERPER_API_KEY for a brief)")
        return 0

    # Stages 2-4 - the QA gate wraps the writer, exactly as production agents do
    write = content_qa.wrap(lambda kw: generate_article(kw, project), project)
    try:
        title, html = write(keyword)
    except content_qa.ContentQAFailed as exc:
        print("NOT PUBLISHABLE:", exc, file=sys.stderr)
        return 4
    except claude_cli.ClaudeLimitError as exc:
        print("Claude limit reached - stopped, run again later:", exc, file=sys.stderr)
        return 5
    print(f"<h1>{title}</h1>\n{html}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
