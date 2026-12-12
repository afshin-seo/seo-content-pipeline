"""Semantic-SEO writing rules (English) + validator + "question fan" helper, shared by the content agents.

Adapted from an NLP-friendly content prompt. Deliberate adjustments vs. the original:
  * output format stays whatever the host pipeline needs (raw HTML + its delimiters), NOT Markdown;
  * "Information Gain" must come from supplied facts / clearly-labelled estimates / technical comparisons - never invented statistics;
  * entity-first rule applies to the FIRST SENTENCE of every H2/H3 block; pronouns are fine inside a block; passive voice is allowed when it is the
    natural choice but should be rare (a rigid ban makes copy robotic and repetitive);
  * English only (Persian sites use fa_quality.py, the Persian port of these rules).

API
    SYSTEM_BLOCK                      text to append to an article writer's system prompt
    CITY_BLOCK                        shorter block for JSON-producing page writers
    question_fan(keyword, n=5)        real searcher questions (Google autocomplete + KWFinder) closest to the keyword
    fan_prompt(keyword)               ready-to-append prompt section with that question fan (or "")
    validate(body_html, keyword)      -> {metrics..., "problems": [...], "score": 0-100}
    revision_notes(report)            -> text telling the model exactly what to fix on a retry
"""
import html as _html
import json
import os
import re

SYSTEM_BLOCK = """

SEMANTIC SEO WRITING RULES (apply to the article body and the FAQ answers; they do NOT change the output format above -- keep raw HTML \
with bare tags and the exact delimiters; ignore any instruction to output Markdown):
1. CHUNKING + ENTITY-FIRST: build every H2/H3 section as an independent block of roughly 120-280 words. The FIRST SENTENCE of every block must name \
the main entity explicitly (e.g. "A tub-to-shower conversion replaces ...", "Metal studs come in ... gauges"), so the block still makes sense if a search \
engine reads it alone. Never open a paragraph or section with a bare pronoun (This, That, It, They, These, Those, There is/are). Pronouns are fine later \
inside a block.
2. SPO SENTENCES: short, linear Subject-Predicate-Object sentences (target 12-20 words). Keep the subject and its verb close together. Prefer the \
active voice; use the passive only when the actor is genuinely unknown. No long parenthetical clauses in the middle of a sentence.
3. ENV DATA: present every quantity, spec, cost driver, time frame or option as Entity - Attribute - Value. Use the single required table for the main \
comparison and bulleted lists ("Item: value") for the rest; never describe numbers vaguely.
4. QUESTION FAN: structure the H2/H3 headings around the question fan supplied in the user message (3-5 real searches), one self-contained answer block \
each; answer the question in the first sentence, then add detail.
5. INFORMATION GAIN: include at least one angle a generic top-10 article lacks -- a technical comparison, a decision rule, a cost-driver breakdown, a \
common-mistake analysis from the contractor's point of view. Use only facts given to you or well-established trade knowledge. Prices and timelines appear \
as clearly labelled ranges/estimates. NEVER invent statistics, studies, percentages or code citations.
6. SEMANTIC CO-OCCURRENCE: weave in the related terms, trade jargon and co-occurring entities naturally (materials, trades, inspections, permits, \
tools) -- no keyword lists, no stuffing.
7. FAQ answers: 35-70 words, self-contained, first sentence restates the entity and answers the question directly.
"""

CITY_BLOCK = """

SEMANTIC SEO RULES for this page copy: start every paragraph with the explicit entity (service or place) instead of a pronoun; write short \
Subject-Predicate-Object sentences in the active voice; keep each paragraph a self-contained block; state specs and requirements as Entity - Attribute - \
Value; make every FAQ answer self-contained (first sentence restates the entity and answers directly); add real information (concrete comparisons, \
decision rules) rather than filler; never invent facts or statistics.
"""

_STOP = {"the", "a", "an", "to", "of", "in", "for", "and", "or", "my", "your", "on", "is", "do", "i", "co", "it", "you", "with", "at", "by", "from",
         "are", "can", "should", "need", "does", "what", "how", "much", "2026", "cost", "costs", "guide", "vs"}
_STOP |= {w.strip().lower() for w in os.environ.get("SEMANTIC_STOP_PLACES", "").split(",") if w.strip()}   # e.g. "austin,texas"
# Keyword-research exports (Google autocomplete "suggest.jsonl" + "related.jsonl"); optional
_ROOT = os.environ.get("KW_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "kw_data")


_JUNKQ = re.compile(r"\b(lowes|lowe's|home depot|menards|costco|walmart|amazon|reddit|youtube|tax|deductible|stands for|stand for|meaning|pdf|jobs?|"
                    r"salary|insurance|loan|mortgage|lawsuit|legal|diy|do it yourself|myself|harbor freight|ikea|uk|australia|canada|nz|ireland|"
                    r"india|kit|prefab kit|stands)\b", re.I)


def _stem(t):
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


def _toks(s):
    return {_stem(t) for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP and len(t) > 1}


# ------------------------------------------------------------------ question fan
_cache = {}


def _load_questions():
    if "q" in _cache:
        return _cache["q"]
    qs = {}
    p = os.path.join(_ROOT, "suggest.jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("mode") != "question":
                continue
            for s in j["s"]:
                k = s.lower().strip()
                if re.match(r"^(how|what|why|when|where|can|does|do|is|are|should|which|who|will)\b", k):
                    qs.setdefault(k, {"vol": 0, "seed": j["seed"]})
    p = os.path.join(_ROOT, "related.jsonl")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            for _seed, rows in j.items():
                for kw, sv, _kd, _cpc in rows:
                    k = kw.lower().strip()
                    if re.match(r"^(how|what|why|when|where|can|does|do|is|are|should|which|who|will)\b", k):
                        e = qs.setdefault(k, {"vol": 0, "seed": _seed})
                        e["vol"] = max(e["vol"], sv or 0)
    _cache["q"] = qs
    return qs


def question_fan(keyword, n=5):
    kt = _toks(keyword)
    if not kt:
        return []
    scored = []
    for q, v in _load_questions().items():
        qt = _toks(q)
        if not qt:
            continue
        overlap = len(kt & qt) / len(kt)
        if _JUNKQ.search(q):
            continue
        if overlap >= 0.5 and len(q.split()) >= 4:
            scored.append((overlap, v["vol"], q))
    scored.sort(key=lambda x: (-x[0], -x[1], len(x[2])))
    out, seen = [], []
    for _o, _v, q in scored:
        qt = _toks(q)
        if any(len(qt & s) / max(len(qt | s), 1) > 0.5 for s in seen):   # drop near-duplicate phrasings
            continue
        seen.append(qt); out.append(q)
        if len(out) >= n:
            break
    return out


def fan_prompt(keyword):
    qs = question_fan(keyword)
    if not qs:
        return ""
    return ("\n\nQUESTION FAN (real searches for this topic -- use 3-5 of these, rephrased naturally, as H2/H3 headings, each answered in a self-contained "
            "block whose first sentence answers the question):\n" + "\n".join(f"- {q}" for q in qs))


# ------------------------------------------------------------------ validator
_AMBIG = re.compile(r"^(this|that|these|those|it|they|there\s+(is|are|was|were)|he|she)\b", re.I)
_PASSIVE = re.compile(r"\b(is|are|was|were|be|been|being)\s+(\w+ly\s+)?(\w+ed|built|made|done|given|seen|taken|used|known|shown|set|put|run|cut|laid|hung|held|found)\b", re.I)


def _text(h):
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def validate(body_html, keyword="", require_structure=True):
    """Score an article body (HTML fragment before the FAQ block is fine either way)."""
    kt = _toks(keyword)
    parts = re.split(r"(?i)(<h[23][^>]*>.*?</h[23]>)", body_html, flags=re.S)
    blocks, head = [], ""
    for chunk in parts:
        if re.match(r"(?i)<h[23]", chunk):
            head = _text(chunk)
        elif chunk.strip():
            blocks.append((head, chunk))
    n_blocks = n_missing = n_long = 0
    for head, chunk in blocks:
        paras = re.findall(r"(?is)<p[^>]*>(.*?)</p>", chunk)
        txt = _text(chunk)
        if not paras or len(txt.split()) < 40:
            continue
        n_blocks += 1
        first = re.split(r"(?<=[.!?])\s+", _text(paras[0]))[0]
        ft = _toks(first)
        want = _toks(head) | kt
        if len(ft & want) < 2 and not (kt and kt <= ft):
            n_missing += 1
        if len(txt.split()) > 330:
            n_long += 1
    paras_all = [_text(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", body_html)]
    ambiguous = sum(1 for p in paras_all if p and _AMBIG.match(p))
    sents = [s for p in paras_all for s in re.split(r"(?<=[.!?])\s+", p) if len(s.split()) >= 4]
    passive = sum(1 for s in sents if _PASSIVE.search(s))
    avg_len = sum(len(s.split()) for s in sents) / max(len(sents), 1)
    long_sents = sum(1 for s in sents if len(s.split()) > 32)
    tables = len(re.findall(r"(?i)<table", body_html))
    lists = len(re.findall(r"(?i)<ul|<ol", body_html))
    problems = []
    if n_blocks and n_missing / n_blocks > 0.25:
        problems.append(f"{n_missing}/{n_blocks} sections do not name the entity in their first sentence")
    if ambiguous > 3:
        problems.append(f"{ambiguous} paragraphs start with a bare pronoun (This/That/It/They/There is)")
    if sents and passive / len(sents) > 0.12:
        problems.append(f"passive voice in {passive}/{len(sents)} sentences")
    if avg_len > 23:
        problems.append(f"average sentence length {avg_len:.0f} words (target 12-20)")
    if long_sents > 6:
        problems.append(f"{long_sents} sentences over 32 words")
    if n_long > 2:
        problems.append(f"{n_long} sections are longer than ~300 words (split them)")
    if require_structure and tables < 1:
        problems.append("no comparison table")
    if require_structure and lists < 2:
        problems.append("fewer than 2 bulleted/numbered lists of Entity: value data")
    score = max(0, 100 - 12 * len(problems) - min(20, ambiguous * 2) - min(15, int(100 * passive / max(len(sents), 1) / 2)))
    return {"sections": n_blocks, "sections_missing_entity": n_missing, "ambiguous_starts": ambiguous, "passive": passive, "sentences": len(sents),
            "avg_sentence_words": round(avg_len, 1), "long_sentences": long_sents, "long_sections": n_long, "tables": tables, "lists": lists,
            "problems": problems, "score": score}


def revision_notes(rep):
    if not rep["problems"]:
        return ""
    return ("Your first draft broke the semantic-SEO rules. Rewrite the WHOLE article (same output format) fixing exactly these problems: "
            + "; ".join(rep["problems"])
            + ". Remember: first sentence of every H2/H3 block names the entity explicitly; no paragraph starts with This/That/It/They; short active "
              "Subject-Predicate-Object sentences; Entity - Attribute - Value lists and one table; no invented statistics.")


# ---------------------------------------------------------------- generic (any-project) article block
ARTICLE_BLOCK = """

SEMANTIC SEO WRITING RULES (apply on top of everything above; they never change the required output format -- keep the exact HTML/JSON/delimiter \
format this task demands and ignore any instruction to output Markdown):
1. CHUNKING + ENTITY-FIRST: build every H2/H3 section as an independent block of roughly 120-280 words. The FIRST SENTENCE of every block must name \
the main entity or topic explicitly (e.g. "A tub-to-shower conversion replaces ...", "Wire transfers settle within ..."), so the block still makes sense \
if a search engine reads it alone. Never open a paragraph or section with a bare pronoun (This, That, It, They, These, Those, There is/are). Pronouns \
are fine later inside a block.
2. SPO SENTENCES: short, linear Subject-Predicate-Object sentences (target 12-20 words). Keep subject and verb close together. Prefer the active \
voice; use the passive only when the actor is genuinely unknown. No long parenthetical clauses in the middle of a sentence.
3. ENV DATA: present quantities, specs, options, steps and cost drivers as Entity - Attribute - Value. Use a table for the main comparison and \
bulleted lists ("Item: value") for the rest wherever the page format allows; never describe numbers vaguely.
4. QUESTION FAN: phrase most H2/H3 headings as the 3-5 real questions a searcher would type about this topic (How much...? What is...? Why...? Can...?), \
each answered in a self-contained block whose first sentence answers the question directly, then adds detail.
5. INFORMATION GAIN: include at least one angle a generic top-10 article lacks -- a technical comparison, a decision rule, a cost-driver breakdown, a \
common-mistake analysis. Use only facts given to you or well-established knowledge. Prices, rates and timelines appear as clearly labelled \
ranges/estimates. NEVER invent statistics, studies, percentages or citations.
6. SEMANTIC CO-OCCURRENCE: weave in the related terms, jargon and co-occurring entities of the topic naturally -- no keyword lists, no stuffing.
7. FAQ answers (if the format has them): 35-70 words, self-contained, first sentence restates the entity and answers the question directly.
"""


def article_addon(keyword=""):
    """Text to append to a project's content-quality block. Honors SEMANTIC_RULES=0 (kill switch)."""
    if os.environ.get("SEMANTIC_RULES", os.environ.get("SBC_SEMANTIC_RULES", "1")) == "0":
        return ""
    return ARTICLE_BLOCK


def enabled():
    return os.environ.get("SEMANTIC_RULES", os.environ.get("SBC_SEMANTIC_RULES", "1")) != "0"

def augment(prompt, kind="page"):
    """Append the page-copy rules (CITY_BLOCK) or article rules to a single-string prompt. No braces, so safe on .format() templates."""
    if not enabled():
        return prompt
    return prompt + (ARTICLE_BLOCK if kind == "article" else CITY_BLOCK)

if __name__ == "__main__":
    import sys
    kw = " ".join(sys.argv[1:]) or "tub to shower conversion"
    print("question fan for:", kw)
    for q in question_fan(kw):
        print(" -", q)


