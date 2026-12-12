"""SEO content pipeline: cannibalization check -> SERP brief -> semantic writing rules -> content QA gate.

The modules import each other by plain name (they add this folder to sys.path), so they work both as
`from seo_pipeline import content_qa` and as scripts (`python seo_pipeline/cannibal_check.py ...`).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
