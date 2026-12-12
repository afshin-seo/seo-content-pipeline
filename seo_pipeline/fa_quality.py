"""Persian (Farsi) port of semantic_seo_rules.py - stage 3 of the pipeline for Persian sites.
The prompt examples and entity list below use an office-furniture store; replace them with your own domain's entities.

* semantic_seo_rules.validate()  -> validate_semantic(): entity-first sections, bare-pronoun starts, passive voice, sentence length,
  section size, table / lists, question headings, FAQ answer length.
* content quality heuristic (filler, AI-cliche, repetition, information density) -> quality_heuristic().
* score(): overall 0-100; the writer regenerates until >= MIN_SCORE (3 attempts, best one wins), adding revision_notes() each retry.
* question_fan(): real Persian searches from Google autocomplete (cached) used as H2/H3 headings.
Pure heuristics (no LLM) so they are cheap and deterministic.
"""
import html as _html
import json
import os
import re

import requests

class sa:  # cache folder (git-ignored)
    DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


os.makedirs(sa.DATA, exist_ok=True)

MIN_SCORE = 75
MAX_ATTEMPTS = 3

SEMANTIC_RULES_FA = """
قوانین سئوی معنایی (روی بدنه مقاله و پاسخ‌های سوالات متداول اعمال شود؛ قالب خروجی HTML تغییر نمی‌کند):
۱. قطعه‌بندی و موجودیت‌محور: هر بخش h2/h3 یک بلوک مستقل ۸۰ تا ۲۰۰ کلمه‌ای باشد. جمله اول هر بلوک «موضوع/موجودیت اصلی» را
   صریحاً نام ببرد (مثلاً «مکانیزم سینکرون زاویه‌ی پشتی و نشیمن را هم‌زمان تنظیم می‌کند…»، «جک گازی ارتفاع صندلی اداری را تغییر می‌دهد…»). هرگز پاراگراف یا بخش را
   با ضمیر مبهم («آن»، «این»، «آن‌ها»، «او») شروع نکنید.
۲. جمله‌های کوتاه فاعل-فعل-مفعول (حدود ۸ تا ۱۸ کلمه) و ترجیحاً معلوم؛ از جمله‌های طولانی با چند پرانتز یا «که» پیاپی بپرهیزید.
   ساخت مجهول («انجام می‌شود»، «داده شده است») فقط وقتی فاعل مشخص نیست.
۳. داده‌ها به‌صورت موجودیت – ویژگی – مقدار: مقایسه اصلی در یک جدول، بقیه در فهرست‌های «مورد: توضیح مشخص». از عبارت مبهم پرهیز کنید.
۴. بادبزن پرسش‌ها: بیشتر تیترها به شکل پرسش‌هایی باشند که مردم واقعاً جست‌وجو می‌کنند (فهرست زیر)؛ جمله اول زیر هر تیتر مستقیماً پاسخ بدهد.
۵. ارزش افزوده: حداقل یک زاویه که مقاله‌های عمومی ندارند (قاعده تصمیم‌گیری، اشتباهات رایج، مقایسه، علائم هشدار). آمار، درصد، مطالعه
   یا ارجاع جعلی هرگز نیاورید؛ فقط دانش پذیرفته‌شده‌ی ارگونومی و مشخصات واقعی محصول.
۶. هم‌وقوعی معنایی: اصطلاحات و موجودیت‌های مرتبط (ساپورت کمر، پشتی ارگونومیک، مکانیزم سینکرون، جک گازی، فوم سرد، پایه پنج‌پر، دسته قابل تنظیم، پارچه مش و…) طبیعی در متن بیایند.
۷. پاسخ سوالات متداول ۳۰ تا ۶۵ کلمه، مستقل، جمله اول موضوع را نام ببرد و مستقیم پاسخ بدهد.
"""

# ------------------------------------------------------------------ question fan (Google autocomplete, cached)
_CACHE_FILE = os.path.join(sa.DATA, "question_fan_cache.json")
_PREFIX = ["آیا", "چرا", "چگونه", "چه", "چند", "کی", "آیا می‌توان"]
_QWORD = re.compile(r"^(آیا|ایا|چرا|چگونه|چطور|چه|چند|کی|کدام|کجا|چیست|می‌?توان)|(؟|\?)$|(چیست|است یا|می‌?شود|خوبه|مضر|خوب است|چقدر|چه زمانی)")


def _tk(s):
    s = s.replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
    return {t for t in re.findall(r"\w+", s) if len(t) > 1}


def question_fan(keyword, n=5):
    try:
        cache = json.load(open(_CACHE_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if keyword not in cache:
        found = []
        for q in [keyword] + [f"{p} {keyword}" for p in _PREFIX] + [keyword + " " + s for s in ("چیست", "چگونه", "مضر است")]:
            try:
                r = requests.get("https://suggestqueries.google.com/complete/search", params={"client": "firefox", "q": q, "hl": "fa"}, timeout=20)
                found += r.json()[1]
            except Exception:                                    # noqa: BLE001
                continue
        cache[keyword] = list(dict.fromkeys(found))
        json.dump(cache, open(_CACHE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    kt = _tk(keyword)
    out, seen = [], []
    for q in cache[keyword]:
        qt = _tk(q)
        if q.strip() == keyword or not _QWORD.search(q) or len(kt & qt) / max(len(kt), 1) < 0.5 or len(q.split()) < 3:
            continue
        if re.search(r"نی نی سایت|دانلود|قیمت|خرید|عکس|فیلم|pdf", q):
            continue
        if any(len(qt & s) / max(len(qt | s), 1) > 0.6 for s in seen):
            continue
        seen.append(qt)
        out.append(q)
        if len(out) >= n:
            break
    return out


def fan_prompt(keyword):
    qs = question_fan(keyword)
    if not qs:
        return ""
    return ("\nبادبزن پرسش‌ها (جست‌وجوهای واقعی؛ ۳ تا ۵ مورد را با بازنویسی طبیعی به‌عنوان تیتر h2/h3 به‌کار ببرید و هرکدام را در یک بلوک مستقل پاسخ بدهید):\n"
            + "\n".join(f"- {q}" for q in qs) + "\n")


# ------------------------------------------------------------------ helpers
def _text(h):
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def _sents(p):
    return [s for s in re.split(r"(?<=[.؟!?؛])\s+", p) if len(s.split()) >= 4]


_AMBIG = re.compile(r"^(آن|آنها|آن‌ها|اینها|این‌ها|او|وی|ایشان|همین|چنین)\b|^(این|آن)\s+(است|هست|می|را|باعث|به|نیز|هم|که|مورد|موضوع|نکته)\b")
_PASSIVE = re.compile(r"(می‌?\s?شود|می‌?\s?شوند|می‌?\s?گردد|می‌?\s?گیرد|شده\s(است|اند|بود|‌اند)|گرفته\s(می|شده)|داده\s(می|شده)|انجام\s(می‌?گیرد|می‌?شود))")
_FILLER = ["در دنیای امروز", "لازم به ذکر است", "قابل ذکر است", "بدون شک", "در پایان باید گفت", "به طور خلاصه", "در عصر حاضر", "سنگ بنای",
           "همان‌طور که می‌دانیم", "در این راستا", "نکته حائز اهمیت", "بدون اطاله کلام", "در حقیقت امر", "به عبارت دیگر می‌توان گفت",
           "از این رو می‌توان گفت", "در نگاه اول", "در واقع،", "علاوه بر این،", "جمع‌بندی اینکه", "به بیان ساده"]
_AI = ["نقش حیاتی", "در قلب", "چشم‌انداز", "همه‌جانبه", "گام مهمی", "پیچیدگی‌های", "کاوش", "غواصی", "بی‌نظیر", "تحول‌آفرین", "بی‌شمار"]


# ------------------------------------------------------------------ semantic validator
def validate_semantic(body_html, keyword=""):
    kt = _tk(keyword)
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
        if not paras or len(txt.split()) < 30:
            continue
        n_blocks += 1
        first = (_sents(_text(paras[0])) or [_text(paras[0])])[0]
        if len(_tk(first) & (_tk(head) | kt)) < 1:
            n_missing += 1
        if len(txt.split()) > 260:
            n_long += 1
    paras_all = [_text(p) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", body_html)]
    ambiguous = sum(1 for p in paras_all if p and _AMBIG.match(p))
    sents = [s for p in paras_all for s in _sents(p)]
    passive = sum(1 for s in sents if _PASSIVE.search(s))
    avg_len = sum(len(s.split()) for s in sents) / max(len(sents), 1)
    long_sents = sum(1 for s in sents if len(s.split()) > 32)
    heads = [_text(h) for h in re.findall(r"(?is)<h[23][^>]*>(.*?)</h[23]>", body_html)]
    qheads = sum(1 for h in heads if _QWORD.search(h))
    faq = body_html.split("سوالات متداول")[-1] if "سوالات متداول" in body_html else ""
    ans = [len(_text(a).split()) for a in re.findall(r"(?is)</h3>\s*<p[^>]*>(.*?)</p>", faq)]
    bad_ans = sum(1 for n in ans if n < 22 or n > 80)
    tables = len(re.findall(r"(?i)<table", body_html))
    lists = len(re.findall(r"(?i)<ul|<ol", body_html))
    problems = []
    if n_blocks and n_missing / n_blocks > 0.25:
        problems.append(f"در {n_missing} از {n_blocks} بخش، جمله اول موضوع اصلی را نام نمی‌برد")
    if ambiguous > 2:
        problems.append(f"{ambiguous} پاراگراف با ضمیر مبهم (آن/این/آن‌ها/او) شروع شده است")
    if sents and passive / len(sents) > 0.25:
        problems.append(f"ساخت مجهول در {passive} از {len(sents)} جمله")
    if avg_len > 20:
        problems.append(f"میانگین طول جمله {avg_len:.0f} کلمه است (هدف ۸ تا ۱۸)")
    if long_sents > 5:
        problems.append(f"{long_sents} جمله بیش از ۳۲ کلمه دارند")
    if n_long > 2:
        problems.append(f"{n_long} بخش بیش از حدود ۲۵۰ کلمه است (تقسیم کنید)")
    if tables < 1:
        problems.append("جدول مقایسه وجود ندارد")
    if lists < 2:
        problems.append("کمتر از ۲ فهرست «مورد: مقدار»")
    if heads and qheads / len(heads) < 0.5:
        problems.append("کمتر از نیمی از تیترها به شکل پرسش جست‌وجوپسند هستند")
    if ans and bad_ans / len(ans) > 0.34:
        problems.append("پاسخ بسیاری از سوالات متداول خارج از بازه ۳۰ تا ۶۵ کلمه است")
    score = max(0, 100 - 11 * len(problems) - min(20, ambiguous * 3) - min(15, int(100 * passive / max(len(sents), 1) / 3)))
    return {"problems": problems, "score": score, "sections": n_blocks, "ambiguous": ambiguous, "passive": passive,
            "sentences": len(sents), "avg_sentence_words": round(avg_len, 1), "tables": tables, "lists": lists}


# ------------------------------------------------------------------ quality heuristic (filler / AI patterns / repetition / density)
def quality_heuristic(body_html):
    text = _text(re.sub(r"(?is)<(style|script).*?</\1>", "", body_html))
    words = text.split()
    n = max(len(words), 1)
    # whole-phrase match: «بدون شک» must not count inside «بدون شکر»    filler = sum(len(re.findall(re.escape(f) + r"(?![؀-ۿ])", text)) for f in _FILLER)
    ai = sum(len(re.findall(re.escape(f) + r"(?![؀-ۿ])", text)) for f in _AI)
    grams = [" ".join(words[i:i + 4]) for i in range(len(words) - 3)]
    rep = 1 - len(set(grams)) / max(len(grams), 1)
    starts = [" ".join(s.split()[:2]) for s in _sents(text)]
    rep_starts = 1 - len(set(starts)) / max(len(starts), 1)
    dens = (len(re.findall(r"[0-9۰-۹]+", text)) + len(re.findall(r"[A-Za-z]{2,}", text))) / n * 100
    problems = []
    if filler:
        problems.append(f"{filler} عبارت کلیشه‌ای/پرکننده")
    if ai > 2:
        problems.append(f"{ai} عبارت کلیشه‌ای هوش مصنوعی")
    if rep > 0.06:
        problems.append("تکرار زیاد عبارت‌های چهارکلمه‌ای")
    if rep_starts > 0.35:
        problems.append("بسیاری از جمله‌ها با دو کلمه یکسان شروع می‌شوند")
    if dens < 1.5:
        problems.append("تراکم اطلاعات پایین (عدد، نام فنی، مشخصات محصول کم است)")
    score = max(0, 100 - 6 * filler - 4 * max(0, ai - 2) - int(rep * 250) - int(rep_starts * 40) - (12 if dens < 1.5 else 0))
    return {"problems": problems, "score": score, "filler": filler, "ai": ai, "repetition": round(rep, 3), "density": round(dens, 1)}


def score(body_html, keyword=""):
    s, q = validate_semantic(body_html, keyword), quality_heuristic(body_html)
    return {"overall": round(0.55 * s["score"] + 0.45 * q["score"]), "semantic": s, "quality": q,
            "problems": s["problems"] + q["problems"]}


def revision_notes(rep):
    if not rep["problems"]:
        return ""
    return ("\n\nنسخه قبلی امتیاز %d از ۱۰۰ گرفت. کل مقاله را (با همان قالب خروجی) دوباره بنویسید و دقیقاً این مشکلات را رفع کنید: %s. "
            "یادآوری: جمله اول هر بخش موضوع را صریحاً نام ببرد؛ هیچ پاراگرافی با آن/این/آن‌ها شروع نشود؛ جمله‌های کوتاه و معلوم؛ "
            "یک جدول و فهرست‌های «مورد: مقدار»؛ عبارت‌های کلیشه‌ای حذف شوند؛ آمار جعلی ننویسید." % (rep["overall"], "؛ ".join(rep["problems"])))


if __name__ == "__main__":
    import sys
    body = open(sys.argv[1], encoding="utf-8").read()
    print(json.dumps(score(body, " ".join(sys.argv[2:])), ensure_ascii=False, indent=1))
