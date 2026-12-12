"""Site configuration for the pipeline.

Every site-specific fact lives in JSON files, never in the code:
  config/projects.json     one entry per site: domain, SERP location, project folder, keyword queue, commercial terms, language
  config/qa_profiles.json  one business profile per site for the content QA gate (what counts as an invented fact)

If a real file is missing the matching *.example.json is used, so the examples run out of the box.
Override the folder with env SEO_PIPELINE_CONFIG, and the base folder that project "dir" entries are relative to with
env SEO_PIPELINE_HOME (default: the repository root).
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CONFIG_DIR = os.environ.get("SEO_PIPELINE_CONFIG") or os.path.join(ROOT, "config")
HOME = os.environ.get("SEO_PIPELINE_HOME") or ROOT
_cache = {}


def _load(name):
    if name in _cache:
        return _cache[name]
    for fn in (f"{name}.json", f"{name}.example.json"):
        p = os.path.join(CONFIG_DIR, fn)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
            data.pop("_comment", None)
            _cache[name] = data
            return data
    _cache[name] = {}
    return {}


def projects():
    """{key: {"domain", "location", "dir", "queue", "pending", "commercial_terms", "lang", "serp", "sitemap"}}"""
    out = {}
    for key, p in _load("projects").items():
        q = dict(p)
        q.setdefault("location", "")
        q.setdefault("dir", key)
        q.setdefault("queue", None)
        q["pending"] = set(q.get("pending") or [""])
        q.setdefault("lang", "en")
        q.setdefault("serp", q["lang"] == "en")
        out[key] = q
    return out


def qa_profiles():
    """{key: "business profile text"}"""
    return dict(_load("qa_profiles"))
