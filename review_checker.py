"""
Google Review Authenticity Checker
Fetches Google Maps reviews via SerpApi, detects fake/AI-generated ones, shows corrected ratings.
"""

import os
import re
import json
import sqlite3
import argparse
import platform
import urllib.parse
from datetime import datetime
from collections import Counter, defaultdict
from dotenv import load_dotenv
from flask import Flask, request, redirect, url_for, jsonify
import anthropic
from serpapi import GoogleSearch

if platform.system() == 'Windows':
    load_dotenv('C:\\credentials\\.env')
else:
    load_dotenv()

ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY')
if not ANTHROPIC_API_KEY:
    raise SystemExit("ERROR: ANTHROPIC_API_KEY not found — add it to C:\\credentials\\.env (local) or Railway env vars (hosted)")

SERPAPI_KEY = os.environ.get('SERPAPI_KEY')
if not SERPAPI_KEY:
    raise SystemExit("ERROR: SERPAPI_KEY not found — sign up free at serpapi.com and add SERPAPI_KEY to C:\\credentials\\.env")

PORT = int(os.environ.get('PORT', 8081))
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'review_history.db')

app = Flask(__name__)
ai_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

# ─── DATABASE ────────────────────────────────────────────────────────────────

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('''CREATE TABLE IF NOT EXISTS analyses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        url TEXT NOT NULL,
        business_name TEXT,
        original_rating REAL,
        adjusted_rating REAL,
        total_reviews INTEGER,
        flagged_count INTEGER,
        analyzed_at TEXT,
        results_json TEXT
    )''')
    conn.commit()
    conn.close()

def save_analysis(url, business_name, original_rating, adjusted_rating,
                  total_reviews, flagged_count, results):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        '''INSERT INTO analyses
           (url, business_name, original_rating, adjusted_rating,
            total_reviews, flagged_count, analyzed_at, results_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (url, business_name, original_rating, adjusted_rating,
         total_reviews, flagged_count,
         datetime.now().isoformat(), json.dumps(results))
    )
    row_id = cur.lastrowid
    conn.commit()
    conn.close()
    return row_id

def get_analysis(analysis_id):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute('SELECT * FROM analyses WHERE id = ?', (analysis_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def get_recent_analyses(limit=10):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        '''SELECT id, url, business_name, original_rating, adjusted_rating,
           total_reviews, flagged_count, analyzed_at
           FROM analyses ORDER BY id DESC LIMIT ?''',
        (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

# ─── SCRAPER (SerpApi) ───────────────────────────────────────────────────────

def _extract_place_id(url):
    """Try to extract a Google place_id directly from a Maps URL."""
    # Format: data=!4m...!1sChIJXXX
    m = re.search(r'!1s(ChIJ[A-Za-z0-9_\-]+)', url)
    if m:
        return m.group(1)
    # Format: place_id=ChIJXXX or place_id:ChIJXXX
    m = re.search(r'place_id[=:](ChIJ[A-Za-z0-9_\-]+)', url)
    if m:
        return m.group(1)
    return None

def _extract_business_name(url):
    """Pull business name out of a /place/NAME/ URL segment."""
    m = re.search(r'/place/([^/@?]+)', url)
    if m:
        raw = m.group(1)
        return urllib.parse.unquote_plus(raw.replace('+', ' ')).strip()
    return None

def _extract_latlng(url):
    """Extract lat,lng from a Maps URL like /@28.123,77.456,17z"""
    m = re.search(r'/@(-?\d+\.\d+),(-?\d+\.\d+)', url)
    if m:
        return m.group(1), m.group(2)
    return None, None

def _search_for_place(query, ll=None):
    """Search Google Maps via SerpApi and return (place_id, name, rating).
    Tries multiple query variations to handle specific location suffixes."""
    queries_to_try = [query]
    # Also try stripping everything after " - " (e.g. "ReSet By Plan B - Sector 42" → "ReSet By Plan B")
    if ' - ' in query:
        queries_to_try.append(query.split(' - ')[0].strip())
    # Also try without trailing location words like "Sector 42", "Phase 2" etc.
    simplified = re.sub(r'\s*[-,]\s*(Sector|Phase|Block|Plot|Floor|Level)\s*\d+.*$', '', query, flags=re.IGNORECASE).strip()
    if simplified and simplified != query and simplified not in queries_to_try:
        queries_to_try.append(simplified)

    for q in queries_to_try:
        params = {
            "engine": "google_maps",
            "q": q,
            "api_key": SERPAPI_KEY,
            "hl": "en",
            "gl": "in",
        }
        if ll and ll[0]:
            params["ll"] = f"@{ll[0]},{ll[1]},15z"

        results = GoogleSearch(params).get_dict()

        # Check local_results
        for r in results.get("local_results", []):
            if r.get("place_id"):
                return r["place_id"], r.get("title", q), r.get("rating")

        # Check place_results (returned for more specific queries)
        place = results.get("place_results") or {}
        if place.get("place_id"):
            return place["place_id"], place.get("title", q), place.get("rating")

    return None, query, None

def _fetch_reviews_serpapi(place_id, max_reviews=150):
    """Paginate through SerpApi Google Maps Reviews and return raw review list."""
    all_reviews = []
    params = {
        "engine": "google_maps_reviews",
        "place_id": place_id,
        "api_key": SERPAPI_KEY,
        "hl": "en",
        "sort_by": "newestFirst",
    }
    while len(all_reviews) < max_reviews:
        data = GoogleSearch(params).get_dict()
        batch = data.get("reviews", [])
        if not batch:
            break
        all_reviews.extend(batch)
        token = data.get("serpapi_pagination", {}).get("next_page_token")
        if not token or len(all_reviews) >= max_reviews:
            break
        params["next_page_token"] = token
    return all_reviews[:max_reviews]

def scrape_reviews(url, max_reviews=150):
    """Fetch reviews from a Google Maps URL using SerpApi."""
    business_info = {'name': 'Unknown Business', 'rating': None, 'review_count': 0}
    reviews = []

    try:
        # Step 1: resolve place_id
        place_id = _extract_place_id(url)
        biz_name = _extract_business_name(url)
        overall_rating = None

        if not place_id:
            # Search for the business by name extracted from URL
            query = biz_name or url
            ll = _extract_latlng(url)
            place_id, biz_name, overall_rating = _search_for_place(query, ll=ll)
            if not place_id:
                business_info['error'] = f'Could not find business on Google Maps for query: "{query}"'
                return business_info, reviews

        business_info['name'] = biz_name or 'Unknown Business'
        business_info['rating'] = overall_rating

        # Step 2: fetch reviews via SerpApi
        raw_reviews = _fetch_reviews_serpapi(place_id, max_reviews)
        business_info['review_count'] = len(raw_reviews)

        # Also get business details (name + rating) from the first result if missing
        if not business_info['rating'] and raw_reviews:
            # Compute from fetched reviews
            ratings = [r.get('rating', 0) for r in raw_reviews if r.get('rating')]
            if ratings:
                business_info['rating'] = round(sum(ratings) / len(ratings), 1)

        # Step 3: normalise into our internal format
        for r in raw_reviews:
            user = r.get('user', {})
            text = r.get('snippet', '') or r.get('text', '') or ''
            reviewer_reviews = 0
            rev_count_raw = user.get('reviews', '')
            if rev_count_raw:
                m = re.search(r'\d+', str(rev_count_raw))
                if m:
                    reviewer_reviews = int(m.group())

            reviews.append({
                'author':           user.get('name', 'Anonymous'),
                'rating':           int(r.get('rating', 0)),
                'date':             r.get('date', ''),
                'text':             text,
                'reviewer_reviews': reviewer_reviews,
                'reviewer_photos':  0,
            })

    except Exception as e:
        business_info['error'] = str(e)

    return business_info, reviews

# ─── HEURISTIC SCORER ────────────────────────────────────────────────────────

_GENERIC_PRAISE = {
    'great', 'amazing', 'excellent', 'wonderful', 'fantastic', 'awesome',
    'best', 'good', 'nice', 'perfect', 'love', 'outstanding', 'superb'
}
_SPECIFIC_NOUNS = {
    'staff', 'food', 'room', 'service', 'product', 'price', 'location',
    'wait', 'manager', 'issue', 'problem', 'quality', 'menu', 'dish',
    'delivery', 'parking', 'table', 'seat', 'order', 'item'
}

def _score_single(review):
    flags = []
    text = review['text'].lower()
    words = re.findall(r'\b\w+\b', text)

    if review['reviewer_reviews'] <= 1:
        flags.append(('single_review_account', 'high'))

    if 0 < len(words) < 10:
        flags.append(('suspiciously_short', 'medium'))

    if len(words) > 300 and len(set(words) & _SPECIFIC_NOUNS) < 3:
        flags.append(('suspiciously_long_generic', 'medium'))

    if review['rating'] == 5 and words:
        generic_hits = len(set(words) & _GENERIC_PRAISE)
        if generic_hits >= 2 and len(words) < 25:
            flags.append(('generic_5star', 'medium'))

    if review['rating'] == 1 and words:
        has_specific = any(n in text for n in _SPECIFIC_NOUNS | {'because', 'when', 'after', 'during'})
        if not has_specific:
            flags.append(('generic_1star', 'medium'))

    if review['rating'] >= 4 and re.search(
        r'\b(terrible|awful|horrible|worst|scam|fraud|fake|cheated|lied)\b', text
    ):
        flags.append(('sentiment_mismatch', 'high'))

    if review['rating'] <= 2 and re.search(
        r'\b(amazing|excellent|wonderful|fantastic|best|perfect|love|recommend)\b', text
    ):
        flags.append(('sentiment_mismatch', 'high'))

    return flags

def _find_date_clusters(reviews):
    counts = Counter(r['date'] for r in reviews if r['date'])
    return {d for d, n in counts.items() if n >= 3}

def _find_repeated_phrases(reviews):
    phrase_sources = defaultdict(set)
    for i, r in enumerate(reviews):
        words = re.findall(r'\b\w+\b', r['text'].lower())
        for j in range(len(words) - 2):
            phrase = ' '.join(words[j:j + 3])
            if len(phrase) > 10:
                phrase_sources[phrase].add(i)
    return {p for p, idxs in phrase_sources.items() if len(idxs) >= 3}

def score_all(reviews):
    """Apply per-review heuristics and global cluster analysis."""
    for r in reviews:
        r['flags'] = _score_single(r)

    clustered_dates = _find_date_clusters(reviews)
    repeated_phrases = _find_repeated_phrases(reviews)

    for r in reviews:
        if r['date'] in clustered_dates:
            if ('date_cluster', 'high') not in r['flags']:
                r['flags'].append(('date_cluster', 'high'))
        text_lower = r['text'].lower()
        if any(p in text_lower for p in repeated_phrases):
            if ('phrase_repeat', 'high') not in r['flags']:
                r['flags'].append(('phrase_repeat', 'high'))

    return clustered_dates, repeated_phrases

def needs_ai(flags):
    high = sum(1 for _, w in flags if w == 'high')
    med = sum(1 for _, w in flags if w == 'medium')
    return high >= 1 or med >= 2

# ─── CLAUDE ANALYZER ─────────────────────────────────────────────────────────

def analyze_with_claude(review):
    flags_str = ', '.join(f[0] for f in review.get('flags', [])) or 'none'
    prompt = f"""Analyze this Google Maps business review for authenticity.

Review text: "{review['text']}"
Star rating: {review['rating']}/5
Reviewer's total Google reviews: {review['reviewer_reviews']}
Heuristic flags: {flags_str}

Classify as exactly one of:
- "genuine": real customer, authentic experience
- "suspicious": likely fake, incentivized, or coordinated
- "ai_generated": clearly AI-written — formulaic, no specifics, generic patterns

Respond with ONLY valid JSON, no extra text:
{{"verdict": "genuine", "reason": "one sentence"}}"""

    try:
        response = ai_client.messages.create(
            model='claude-sonnet-4-6',
            max_tokens=120,
            messages=[{'role': 'user', 'content': prompt}]
        )
        result = json.loads(response.content[0].text.strip())
        if result.get('verdict') not in ('genuine', 'suspicious', 'ai_generated'):
            result['verdict'] = 'suspicious'
        return result
    except Exception as e:
        return {'verdict': 'suspicious', 'reason': f'Analysis error: {str(e)}'}

# ─── FULL PIPELINE ────────────────────────────────────────────────────────────

def run_analysis(url):
    business_info, reviews = scrape_reviews(url)

    if not reviews:
        empty_stats = {
            'total': 0, 'genuine': 0, 'suspicious': 0, 'ai_generated': 0,
            'flagged': 0, 'original_rating': business_info.get('rating'),
            'adjusted_rating': business_info.get('rating'), 'differences': []
        }
        return business_info, [], empty_stats

    # Heuristic scoring
    clustered_dates, repeated_phrases = score_all(reviews)

    # AI analysis for flagged reviews
    for r in reviews:
        if needs_ai(r['flags']):
            result = analyze_with_claude(r)
            r['verdict'] = result['verdict']
            r['reason'] = result.get('reason', '')
        else:
            r['verdict'] = 'genuine'
            r['reason'] = ''

    # Adjusted rating: exclude suspicious + ai_generated
    genuine_ratings = [r['rating'] for r in reviews
                       if r['verdict'] == 'genuine' and r['rating'] > 0]
    adjusted = round(sum(genuine_ratings) / len(genuine_ratings), 1) if genuine_ratings else None

    counts = Counter(r['verdict'] for r in reviews)
    flagged = counts['suspicious'] + counts['ai_generated']

    # Differences summary
    differences = []
    for d in clustered_dates:
        n = sum(1 for r in reviews if r['date'] == d)
        differences.append(f'{n} reviews posted on "{d}" — possible coordinated campaign')
    if repeated_phrases:
        differences.append(
            f'{len(repeated_phrases)} repeated phrases found across multiple reviews — suggests templated content'
        )
    single = sum(1 for r in reviews if r['reviewer_reviews'] <= 1)
    if single:
        differences.append(f'{single} reviews from accounts with ≤1 total review — likely new or fake accounts')
    if counts['ai_generated']:
        differences.append(f'{counts["ai_generated"]} reviews identified as AI-generated by Claude')
    if counts['suspicious']:
        differences.append(f'{counts["suspicious"]} reviews flagged as suspicious or incentivized')

    stats = {
        'total': len(reviews),
        'genuine': counts['genuine'],
        'suspicious': counts['suspicious'],
        'ai_generated': counts['ai_generated'],
        'flagged': flagged,
        'original_rating': business_info.get('rating'),
        'adjusted_rating': adjusted,
        'differences': differences,
    }
    return business_info, reviews, stats

# ─── HTML / CSS ───────────────────────────────────────────────────────────────

_CSS = """
:root {
  --bg: #161021; --surface: #352D42; --surface2: #2A2338;
  --border: #443152; --text: #FAF9FC; --muted: #A7A1B2;
  --primary: #D9008D; --positive: #008043;
  --negative: #E01E00; --warning: #FF8000; --info: #6D17CE;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: var(--bg); color: var(--text); font-family: 'Inter', system-ui, sans-serif; min-height: 100vh; }
a { color: var(--primary); text-decoration: none; }
a:hover { text-decoration: underline; }

.nav { background: var(--surface2); border-bottom: 1px solid var(--border); padding: 0 32px;
       display: flex; align-items: center; gap: 20px; height: 56px; }
.nav-brand { color: var(--primary); font-weight: 700; font-size: 16px; }
.nav-link { color: var(--muted); font-size: 14px; }
.nav-link:hover { color: var(--text); text-decoration: none; }

.container { max-width: 1100px; margin: 0 auto; padding: 40px 24px; }

.hero { text-align: center; padding: 60px 24px 40px; }
.hero h1 { font-size: 30px; font-weight: 700; letter-spacing: -0.5px; margin-bottom: 10px; }
.hero p  { color: var(--muted); font-size: 15px; max-width: 540px; margin: 0 auto 32px; }

.form-card { background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
             padding: 28px; max-width: 660px; margin: 0 auto; }
.form-card label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 8px;
                   text-transform: uppercase; letter-spacing: 0.5px; }
.form-card textarea { width: 100%; background: var(--bg); border: 1px solid var(--border);
                      border-radius: 8px; color: var(--text); padding: 14px; font-size: 14px;
                      resize: vertical; min-height: 110px; }
.form-card textarea:focus { outline: none; border-color: var(--primary); }
.btn { display: inline-flex; align-items: center; gap: 8px; background: var(--primary);
       color: #fff; border: none; border-radius: 8px; padding: 11px 26px; font-size: 14px;
       font-weight: 600; cursor: pointer; transition: opacity .15s; }
.btn:hover { opacity: .88; }
.btn:disabled { opacity: .5; cursor: not-allowed; }
.btn-ghost { background: var(--surface); border: 1px solid var(--border); color: var(--text); }
.btn-sm { padding: 7px 14px; font-size: 13px; }
.spinner { width: 16px; height: 16px; border: 2px solid #ffffff55; border-top-color: #fff;
           border-radius: 50%; animation: spin .7s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }

.section-title { font-size: 17px; font-weight: 700; margin-bottom: 16px;
                 display: flex; align-items: center; gap: 10px; }
.count-badge { background: var(--border); border-radius: 20px; padding: 2px 10px;
               font-size: 12px; font-weight: 600; color: var(--muted); }

.business-header { background: var(--surface); border: 1px solid var(--border);
                   border-radius: 12px; padding: 24px 28px; margin-bottom: 22px; }
.business-name { font-size: 21px; font-weight: 700; margin-bottom: 14px; }
.rating-row { display: flex; gap: 16px; flex-wrap: wrap; }
.rating-badge { background: var(--bg); border: 1px solid var(--border); border-radius: 10px;
                padding: 14px 20px; text-align: center; min-width: 170px; }
.rating-badge .lbl  { font-size: 11px; text-transform: uppercase; letter-spacing: .5px;
                      color: var(--muted); margin-bottom: 4px; }
.rating-badge .val  { font-size: 28px; font-weight: 800; }
.rating-badge .sub  { font-size: 12px; color: var(--muted); margin-top: 2px; }
.rating-badge.adjusted .val { color: var(--positive); }
.rating-badge.original  .val { color: var(--warning); }

.stats-bar { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 22px; }
.stat-chip { background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
             padding: 10px 16px; display: flex; align-items: center; gap: 10px; }
.dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
.stat-chip .n { font-size: 20px; font-weight: 700; }
.stat-chip .l { font-size: 12px; color: var(--muted); }

.diff-card { background: var(--surface2); border: 1px solid var(--border); border-radius: 10px;
             padding: 18px 22px; margin-bottom: 26px; }
.diff-card h3 { font-size: 12px; text-transform: uppercase; letter-spacing: .5px;
                color: var(--muted); margin-bottom: 12px; }
.diff-card ul  { list-style: none; display: flex; flex-direction: column; gap: 8px; }
.diff-card li  { font-size: 14px; display: flex; align-items: flex-start; gap: 8px; line-height: 1.5; }
.diff-card li::before { content: "⚠"; color: var(--warning); flex-shrink: 0; margin-top: 1px; }

.reviews-grid { display: flex; flex-direction: column; gap: 12px; }
.review-card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
               padding: 16px 20px; border-left: 4px solid var(--border); }
.review-card.genuine     { border-left-color: var(--positive); }
.review-card.suspicious  { border-left-color: var(--warning); }
.review-card.ai_generated { border-left-color: var(--negative); }

.rmeta { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
.r-author { font-weight: 600; font-size: 14px; }
.r-stars  { color: #FFC107; font-size: 14px; }
.r-date   { font-size: 12px; color: var(--muted); }
.r-stat   { font-size: 11px; color: var(--muted); background: var(--bg);
            border-radius: 4px; padding: 2px 6px; }
.r-verdict { font-size: 11px; font-weight: 600; border-radius: 4px; padding: 2px 8px;
             text-transform: uppercase; letter-spacing: .3px; margin-left: auto; white-space: nowrap; }
.r-verdict.genuine     { background: #00804320; color: var(--positive); }
.r-verdict.suspicious  { background: #FF800022; color: var(--warning); }
.r-verdict.ai_generated { background: #E01E0020; color: var(--negative); }
.r-text   { font-size: 14px; line-height: 1.6; margin-bottom: 8px; }
.flags    { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.flag     { font-size: 11px; background: var(--bg); border: 1px solid var(--border);
            border-radius: 4px; padding: 2px 8px; color: var(--muted); }
.flag.high   { border-color: var(--negative); color: var(--negative); }
.flag.medium { border-color: var(--warning);  color: var(--warning); }
.r-reason { font-size: 12px; color: var(--muted); font-style: italic; margin-top: 6px; }

.history-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr));
                gap: 12px; margin-top: 20px; }
.hcard { background: var(--surface); border: 1px solid var(--border); border-radius: 10px;
         padding: 16px 18px; display: block; transition: border-color .15s; }
.hcard:hover { border-color: var(--primary); text-decoration: none; }
.hcard .hname { font-weight: 600; font-size: 14px; color: var(--text); margin-bottom: 4px; }
.hcard .hmeta { font-size: 12px; color: var(--muted); margin-bottom: 8px; }
.hcard .hrats { display: flex; gap: 14px; font-size: 13px; }

.toolbar { display: flex; gap: 10px; margin-bottom: 22px; flex-wrap: wrap; align-items: center; }
.error-box { background: #E01E0015; border: 1px solid var(--negative); border-radius: 10px;
             padding: 18px 22px; color: var(--negative); }

@media print {
  .nav,.toolbar { display: none !important; }
  body { background: #fff; color: #111; }
  .review-card,.business-header,.diff-card,.stat-chip,.form-card
    { background: #fff; border: 1px solid #ddd; }
  .review-card.genuine     { border-left-color: #008043; }
  .review-card.suspicious  { border-left-color: #FF8000; }
  .review-card.ai_generated { border-left-color: #E01E00; }
}
"""

def _stars(n):
    n = int(n or 0)
    return '★' * n + '☆' * (5 - n)

def _page(title, body, *, extra_head=''):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>{_CSS}</style>
{extra_head}
</head>
<body>
<nav class="nav">
  <span class="nav-brand">Review Checker</span>
  <a class="nav-link" href="/">Home</a>
</nav>
{body}
</body>
</html>"""

def _landing(recent):
    hist = ''
    if recent:
        cards = ''
        for a in recent:
            orig = f"★ {a['original_rating']}" if a['original_rating'] else 'N/A'
            adj  = f"★ {a['adjusted_rating']}"  if a['adjusted_rating']  else 'N/A'
            dt   = (a['analyzed_at'] or '')[:10]
            cards += f"""
            <a class="hcard" href="/report/{a['id']}">
              <div class="hname">{a['business_name'] or 'Unknown'}</div>
              <div class="hmeta">{dt} &middot; {a['total_reviews']} reviews &middot; {a['flagged_count'] or 0} flagged</div>
              <div class="hrats">
                <span style="color:var(--warning)">{orig} Google</span>
                <span style="color:var(--positive)">{adj} Adjusted</span>
              </div>
            </a>"""
        hist = f"""<div class="container" style="padding-top:0">
          <div class="section-title">Recent Analyses <span class="count-badge">{len(recent)}</span></div>
          <div class="history-grid">{cards}</div>
        </div>"""

    body = f"""
    <div class="hero">
      <h1>Google Review Authenticity Checker</h1>
      <p>Paste one or more Google Maps business URLs to detect fake, suspicious, and AI-generated reviews — and see the corrected rating.</p>
      <div class="form-card">
        <form method="POST" action="/analyze" id="af">
          <label>Google Maps URLs &mdash; one per line</label>
          <textarea name="urls" placeholder="https://www.google.com/maps/place/..."></textarea>
          <div style="margin-top:16px;display:flex;gap:12px;align-items:center">
            <button type="submit" class="btn" id="sb">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/>
              </svg>
              Analyze Reviews
            </button>
            <span style="font-size:12px;color:var(--muted)">~30–90 s per URL</span>
          </div>
        </form>
      </div>
    </div>
    {hist}
    <script>
    document.getElementById('af').addEventListener('submit', function() {{
      var b = document.getElementById('sb');
      b.disabled = true;
      b.innerHTML = '<div class="spinner"></div> Analyzing&hellip;';
    }});
    </script>"""
    return _page('Review Checker', body)

def _report(biz, reviews, stats, analysis_id=None):
    orig = stats.get('original_rating')
    adj  = stats.get('adjusted_rating')

    orig_badge = f"""<div class="rating-badge original">
      <div class="lbl">Google Rating</div>
      <div class="val">{orig}</div>
      <div class="sub">{stats.get('total', 0)} reviews</div>
    </div>""" if orig else ''

    adj_badge = f"""<div class="rating-badge adjusted">
      <div class="lbl">Adjusted Rating</div>
      <div class="val">{adj}</div>
      <div class="sub">after removing {stats.get('flagged', 0)} flagged</div>
    </div>""" if adj else ''

    dot_colors = {'total': 'var(--info)', 'genuine': 'var(--positive)',
                  'suspicious': 'var(--warning)', 'ai_generated': 'var(--negative)'}
    dot_labels = {'total': 'Total', 'genuine': 'Genuine',
                  'suspicious': 'Suspicious', 'ai_generated': 'AI-Generated'}
    stats_html = ''.join(
        f"""<div class="stat-chip">
          <div class="dot" style="background:{dot_colors[k]}"></div>
          <div><div class="n">{stats.get(k, 0)}</div><div class="l">{dot_labels[k]}</div></div>
        </div>"""
        for k in ['total', 'genuine', 'suspicious', 'ai_generated']
    )

    diff_html = ''
    if stats.get('differences'):
        items = ''.join(f'<li>{d}</li>' for d in stats['differences'])
        diff_html = f"""<div class="diff-card">
          <h3>Differences Found</h3><ul>{items}</ul>
        </div>"""

    cards = ''
    for r in reviews:
        verdict = r.get('verdict', 'genuine')
        flags_html = ''
        if r.get('flags'):
            chips = ''.join(
                f'<span class="flag {w}">{f.replace("_", " ")}</span>'
                for f, w in r['flags']
            )
            flags_html = f'<div class="flags">{chips}</div>'
        reason_html = f'<div class="r-reason">{r["reason"]}</div>' if r.get('reason') else ''
        stat_chip = (f'<span class="r-stat">{r["reviewer_reviews"]} reviews</span>'
                     if r.get('reviewer_reviews') else '')
        v_label = verdict.replace('_', '-')
        text_body = r.get('text') or '<em style="color:var(--muted)">No text</em>'
        cards += f"""
        <div class="review-card {verdict}">
          <div class="rmeta">
            <span class="r-author">{r.get('author', 'Anonymous')}</span>
            <span class="r-stars">{_stars(r.get('rating', 0))}</span>
            <span class="r-date">{r.get('date', '')}</span>
            {stat_chip}
            <span class="r-verdict {verdict}">{v_label}</span>
          </div>
          <div class="r-text">{text_body}</div>
          {flags_html}{reason_html}
        </div>"""

    pdf_btn = ('<button class="btn btn-ghost btn-sm" onclick="window.print()">Export PDF</button>'
               if analysis_id else '')

    body = f"""<div class="container">
      <div class="toolbar">
        <a href="/" class="btn btn-ghost btn-sm">&#8592; New Analysis</a>
        {pdf_btn}
      </div>
      <div class="business-header">
        <div class="business-name">{biz.get('name', 'Unknown Business')}</div>
        <div class="rating-row">{orig_badge}{adj_badge}</div>
      </div>
      <div class="stats-bar">{stats_html}</div>
      {diff_html}
      <div class="section-title">Reviews <span class="count-badge">{len(reviews)}</span></div>
      <div class="reviews-grid">{cards}</div>
    </div>"""
    return _page(f"{biz.get('name', 'Report')} — Review Checker", body)

def _error_page(msg):
    body = f"""<div class="container">
      <a href="/" class="btn btn-ghost btn-sm" style="margin-bottom:20px;display:inline-flex">&#8592; Back</a>
      <div class="error-box"><strong>Error:</strong> {msg}</div>
    </div>"""
    return _page('Error — Review Checker', body)

# ─── ROUTES ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return _landing(get_recent_analyses())

@app.route('/analyze', methods=['POST'])
def analyze():
    raw  = request.form.get('urls', '')
    urls = [u.strip() for u in raw.splitlines() if u.strip()]
    if not urls:
        return redirect(url_for('index'))

    url = urls[0]  # analyze first URL; multi-URL batch via /api/analyze
    try:
        biz, reviews, stats = run_analysis(url)
        if biz.get('error') and not reviews:
            return _error_page(
                f"Could not scrape reviews from that URL. "
                f"Make sure it's a valid Google Maps business page.<br><br>"
                f"<small>Detail: {biz['error']}</small>"
            ), 422

        aid = save_analysis(
            url=url,
            business_name=biz.get('name'),
            original_rating=stats.get('original_rating'),
            adjusted_rating=stats.get('adjusted_rating'),
            total_reviews=stats.get('total', 0),
            flagged_count=stats.get('flagged', 0),
            results={'business_info': biz, 'reviews': reviews, 'stats': stats}
        )
        return redirect(url_for('report', analysis_id=aid))
    except Exception as e:
        return _error_page(str(e)), 500

@app.route('/report/<int:analysis_id>')
def report(analysis_id):
    row = get_analysis(analysis_id)
    if not row:
        return redirect(url_for('index'))
    data = json.loads(row['results_json'])
    return _report(data['business_info'], data['reviews'], data['stats'], analysis_id)

@app.route('/api/analyze', methods=['POST'])
def api_analyze():
    body = request.get_json(force=True) or {}
    urls = body.get('urls', [])
    if not urls:
        return jsonify({'error': 'No URLs provided'}), 400

    results = []
    for url in urls:
        biz, reviews, stats = run_analysis(url)
        aid = save_analysis(
            url=url,
            business_name=biz.get('name'),
            original_rating=stats.get('original_rating'),
            adjusted_rating=stats.get('adjusted_rating'),
            total_reviews=stats.get('total', 0),
            flagged_count=stats.get('flagged', 0),
            results={'business_info': biz, 'reviews': reviews, 'stats': stats}
        )
        results.append({
            'analysis_id': aid,
            'url': url,
            'business': biz.get('name'),
            'stats': stats
        })
    return jsonify({'results': results})

# ─── MAIN ──────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--no-open', action='store_true', help='Skip auto-opening browser')
    args = parser.parse_args()

    init_db()

    if not args.no_open:
        import webbrowser
        import threading
        threading.Timer(1.2, lambda: webbrowser.open(f'http://localhost:{PORT}')).start()

    print(f'Review Checker running at http://localhost:{PORT}')
    app.run(host='0.0.0.0', port=PORT, debug=False)
