# Semantic-SEO writing standard (English sites)

Applies to every article, page, category description, FAQ and meta text written for a site. Automated agents load the same
rules from `seo_pipeline/semantic_seo_rules.py`; this file is the human version. Site-specific rules (brand voice, legal
"must not" lists, verified business facts) always win over this file. Persian sites use `seo_pipeline/fa_quality.py`.

1. **Chunking + entity-first.** Each H2/H3 is a self-contained block of ~120-280 words. The first sentence names the topic explicitly
   ("A tankless water heater heats water on demand ..."). Never open a paragraph with This/That/It/They/There is.
2. **SPO sentences.** Short, active Subject-Predicate-Object sentences, 12-20 words. Passive only when the actor is unknown.
3. **Entity - Attribute - Value data.** Specs, costs, deadlines, options as a table or "Item: value" bullets - never vague numbers.
4. **Question fan.** Headings are the real questions people type (How much / What is / Why / Can / Is). The first sentence under each heading answers it.
5. **Information gain.** Add at least one angle a generic top-10 page lacks (decision rule, cost-driver breakdown, common mistakes, comparison).
   Facts only from the business / official sources or labelled estimates. **Never invent statistics, studies, percentages or citations.**
6. **Semantic co-occurrence.** Use the topic's natural related terms and entities - no keyword lists, no stuffing.
7. **FAQ answers** 35-70 words, self-contained; the first sentence restates the subject and answers directly.
8. Output format is whatever the CMS needs (HTML blocks) - never Markdown into WordPress.

Self-check before publishing (aim for 80+):

```bash
python -c "import sys; from seo_pipeline import semantic_seo_rules as s; print(s.validate(open(sys.argv[1], encoding='utf-8').read(), sys.argv[2]))" page.html "main keyword"
```

## Step 1 - Cannibalization test (right after choosing the keyword)

`python -m seo_pipeline.cannibal_check check --project <key> "keyword"` -> OK / WARN / BLOCK.

It tests the keyword against live + scheduled pages and posts, the site's keyword queue, Search Console (which URL Google
already shows for it) and the live SERP (do our URLs already rank?). Service / city / location / category / product pages OWN
commercial queries (company, near me, services, delivery, store ...): an article on such a keyword is BLOCKED; informational
articles that support a money page are fine.

- BLOCK -> do not write it; update the owner page or pick a different long-tail. Human override: `cannibal_check allow --project <key> "keyword"`.
- Existing conflicts on a site: `cannibal_check audit --project <key>`.
- Incidental rankings: if a page ranks for the query only incidentally (its title/URL is not about it) and the query has demand,
  the check returns OPPORTUNITY instead of BLOCK - write the dedicated page (a landing page if commercial) and link to it from the
  incidental page. Find such queries with `cannibal_check opportunities --project <key>`.

## Step 2 - SERP brief (before writing or editing any article)

Never write from memory alone. Build the brief from what already ranks:
`python -m seo_pipeline.serp_brief "main keyword" --project <key> [--related "kw2|kw3"]`

It studies the Google results + the top competitor pages and produces intent, angle, outline, People-Also-Ask list, entities,
LSI terms, gaps and target length (saved in `seo_pipeline/briefs/<project>__<keyword>.md`). If the brief reports
"needs manual research", check a keyword tool (see `python -m seo_pipeline.serp_brief --pending`) before writing.

## Order

1) cannibal check -> 2) SERP brief -> 3) write with the 7 rules -> 4) content QA gate. If step 1 blocks, nothing else runs.
`python -m seo_pipeline.pipeline --project <key> "keyword"` runs steps 1 and 2 in one command.
