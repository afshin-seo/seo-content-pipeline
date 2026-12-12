# SEO Content Pipeline

A quality pipeline that sits in front of AI article writers. Before a single word is written it checks that the
keyword does not compete with a page the site already has; it then studies what ranks, makes Claude write to a strict
semantic-SEO standard, and refuses to publish any draft that fails a 40-point editorial QA.

It runs in production behind a dozen automated content agents for English and Persian (Farsi) business websites
(WordPress and Webflow), from service businesses to e-commerce stores.

## How it works

```mermaid
flowchart LR
    K[Keyword from the queue] --> C{1. Cannibalization check}
    C -- BLOCK --> X[Not written<br/>row marked Blocked-Cannibal]
    C -- needs landing page --> L[Not written<br/>row marked Needs-Landing-Page]
    C -- OK / WARN --> B[2. SERP brief]
    B --> W[3. Claude writes with<br/>semantic-SEO rules]
    W --> V{Semantic score >= 80?}
    V -- no, one rewrite with exact fixes --> W
    V -- yes --> Q{4. Content QA gate<br/>40-point rubric}
    Q -- FAIL after 2 fix rounds --> F[Not published]
    Q -- PASS --> P[Scheduled / published]
```

| Stage | Module | What it does |
|---|---|---|
| 1. Cannibalization | `cannibal_check.py` | Compares the keyword with every live and scheduled post/page (WordPress REST or XML sitemap), 90 days of Search Console query x page data, the live SERP and the site's own keyword queue. Page **type** decides ownership: service, city, category and product pages own commercial queries. Also finds incidental rankings that deserve their own page. |
| 1b. New page or edit? | `serp_decide.py` | Reads page one and compares the ranking page types with ours: EDIT, NEW, NEW_TYPE, BORDERLINE or NO_PAGE. |
| 2. SERP brief | `serp_brief.py` | Crawls the top competitors, extracts outline consensus, People-Also-Ask, entities and LSI terms, then one Claude call turns that into a brief: intent, angle, outline, gaps, target length. Competitor text is analysed, never copied. |
| 3. Semantic rules | `semantic_seo_rules.py`, `fa_quality.py` | Seven writing rules (entity-first blocks, short active sentences, Entity-Attribute-Value tables, question-fan headings, information gain, no invented statistics) plus a deterministic 0-100 validator. `fa_quality.py` is the Persian port with Persian filler / AI-cliche detection. |
| 4. Content QA | `content_qa.py` | A 40-point, 8-area rubric with critical fails (invented facts, wrong intent, AI prose, broken markup). Up to two targeted fix rounds that may not drop links or headings; a draft that still fails is never published. Every verdict is logged. |
| LLM access | `claude_cli.py` | Anthropic API first, Claude Code CLI second. On a usage limit the run **stops** and resumes next time; no cheaper model ever writes the text. |

`pipeline.py` runs stages 1-2 for hand-written articles. Exit codes: `0` proceed, `2` blocked by the cannibal check, `3` needs a landing page instead.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env                                   # ANTHROPIC_API_KEY, SERPER_API_KEY
cp config/projects.example.json config/projects.json   # your sites
cp config/qa_profiles.example.json config/qa_profiles.json

python -m seo_pipeline.cannibal_check check --project example "tankless water heater cost"
python -m seo_pipeline.pipeline --project example "how long does a water heater last"
python examples/writer_agent_example.py --project example "how long does a water heater last"
```

Each site folder (`dir` in `projects.json`) holds that site's own `.env` with `WP_URL`, `WP_USERNAME`, `WP_APP_PASSWORD`,
`GSC_SITE_URL` and `GSC_SERVICE_ACCOUNT_FILE`, plus its keyword queue (`keywords.csv` or `.xlsx`).

### Wiring it into an existing writer agent

```python
from seo_pipeline import cannibal_check, content_qa

def generate_article(keyword, category):
    cannibal_check.preflight("example", keyword)          # raises CannibalBlocked on BLOCK
    ...                                                   # your prompt + serp_brief.brief_block(...) + SYSTEM_BLOCK
    return title, html

generate_article = content_qa.wrap(generate_article, "example")   # raises ContentQAFailed on FAIL
```

## Switches

| Env var | Effect |
|---|---|
| `CANNIBAL_CHECK=0` | skip stage 1 |
| `SERP_BRIEF=0` / `SERP_SOURCE=off` | skip the brief / all SERP lookups |
| `SEMANTIC_RULES=0` | skip the semantic rules |
| `CONTENT_QA=0` / `CONTENT_QA_SOFT=1` | skip the QA gate / log only, never block |
| `CLAUDE_API_FIRST=0`, `CLAUDE_CLI_DISABLE=1` | choose the LLM route |

## Persian (Farsi) support

- `cannibal_check` tokenises Persian text, unifies Arabic and Persian letter forms (ي/ی, ك/ک), drops Persian function words, and recognises Persian question and purchase-intent words.
- `fa_quality.py` validates Persian articles: entity-first blocks, ambiguous-pronoun openings, passive voice, sentence length, question headings, filler and AI-cliche phrases, repetition and information density.
- `content_qa` reviews Persian drafts by Persian style norms and writes its fixes in Persian (`"lang": "fa"` in `projects.json`).

## Built with

- [Claude](https://www.anthropic.com/claude) (Anthropic API and Claude Code) writes and reviews the text.
- The content QA rubric is adapted from the free **`seo-content-qa`** Claude skill by RomeoSEO (MIT licence). Credit to its authors; the rubric is theirs, the gate, fix loop and Persian mode are this project's.
- Other third-party Claude SEO skills (installed separately, **not part of this repository**) are used alongside the pipeline as advisors for audits, CTR work and AI-search visibility.
- SERP data: [Serper.dev](https://serper.dev) (replaceable in `serp_brief.serp()`).

## Licence

MIT, see [LICENSE](LICENSE).
