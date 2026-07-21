#!/usr/bin/env python3
"""
Coortx Core — Local session search with substring + TF-IDF semantic ranking.

Pure Python implementation — no external API dependencies.
"""
import json
import math
import os
import re
import glob
from collections import Counter
from datetime import datetime

# ---------------------------------------------------------------------------
# Path configuration — all paths derived from a single env-var-controlled root
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

SESSIONS_DIR = os.path.join(DATA_DIR, 'sessions')
SAVED_SEARCHES_FILE = os.path.join(DATA_DIR, 'saved-searches.json')
INDEX_CACHE = os.path.join(DATA_DIR, 'search-index-cache.json')

_CACHE = {"docs": None, "mtime": 0.0, "scope": None}

# TF-IDF matrix cache: keyed on (mtime, scope, enhanced) so it only rebuilds
# when the underlying session docs change — not on every query.
_TFIDF_CACHE = {"key": None, "idf": None, "dvecs": None}


def _sessions_max_mtime():
    """Latest mtime across all session JSONL files."""
    try:
        files = glob.glob(os.path.join(SESSIONS_DIR, "*.jsonl"))
        return max((os.path.getmtime(f) for f in files), default=0.0)
    except OSError:
        return 0.0


def _tokenize(text):
    return re.findall(r"[a-zA-Z][a-zA-Z0-9_-]{2,}", (text or "").lower())


_SYNONYMS = {
    "vault": ["obsidian", "notes", "wiki"],
    "obsidian": ["vault", "notes"],
    "deploy": ["ship", "release", "production"],
    "bug": ["fix", "error", "broken"],
    "session": ["chat", "window"],
    "task": ["todo", "board"],
    "migrate": ["migration", "move", "transfer"],
    "repo": ["git", "repository", "github"],
}


def _expand_text(text):
    tokens = _tokenize(text)
    extra = list(tokens)
    for i in range(len(tokens) - 1):
        extra.append(tokens[i] + "_" + tokens[i + 1])
    for t in tokens:
        for syn in _SYNONYMS.get(t, []):
            extra.append(syn)
    return " ".join(extra)


def _load_saved_searches():
    try:
        if os.path.exists(SAVED_SEARCHES_FILE):
            with open(SAVED_SEARCHES_FILE) as f:
                return json.load(f).get("queries", [])
    except Exception:
        pass
    return []


def save_search_query(query):
    """Pin a search query for quick-access chips."""
    q = (query or "").strip()
    if len(q) < 2:
        return
    queries = _load_saved_searches()
    if q not in queries:
        queries.insert(0, q)
    queries = queries[:12]
    os.makedirs(os.path.dirname(SAVED_SEARCHES_FILE), exist_ok=True)
    with open(SAVED_SEARCHES_FILE, "w") as f:
        json.dump({"queries": queries}, f, indent=2)


def list_saved_searches():
    return _load_saved_searches()


def _session_docs(scope="all"):
    """Build searchable documents per session: title + user prompts."""
    max_mt = _sessions_max_mtime()
    if _CACHE["docs"] is not None and _CACHE["mtime"] == max_mt and _CACHE["scope"] == scope:
        return _CACHE["docs"]

    today = datetime.now().strftime("%Y-%m-%d")
    docs = []
    for jsonl in glob.glob(os.path.join(SESSIONS_DIR, "*.jsonl")):
        sid = os.path.basename(jsonl).replace(".jsonl", "")
        mtime = os.path.getmtime(jsonl)
        file_date = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        if scope == "today" and file_date != today:
            continue

        parts = []
        msg_count = 0
        try:
            with open(jsonl) as f:
                for line in f:
                    msg_count += 1
                    try:
                        entry = json.loads(line)
                        if entry.get("kind") == "Prompt":
                            for c in entry.get("data", {}).get("content", []):
                                if c.get("kind") == "text":
                                    parts.append(c.get("data", ""))
                    except Exception:
                        pass
        except Exception:
            continue
        if msg_count == 0:
            continue

        body = " ".join(parts)[-8000:]
        docs.append({
            "sid_full": sid,
            "sid": sid[:8],
            "file_date": file_date,
            "mtime": mtime,
            "text": body,
            "msg_count": msg_count,
        })
    _CACHE["docs"] = docs
    _CACHE["mtime"] = max_mt
    _CACHE["scope"] = scope
    return docs


def _build_idf(docs):
    """Document frequency per token."""
    df = Counter()
    for d in docs:
        for t in set(_tokenize(d["text"])):
            df[t] += 1
    n = len(docs) or 1
    return {t: math.log((n + 1) / (df[t] + 1)) + 1 for t in df}


def _tfidf_vector(text, idf, expand=False):
    raw = _expand_text(text) if expand else text
    tf = Counter(_tokenize(raw))
    vec = {}
    for t, c in tf.items():
        if t in idf:
            vec[t] = (1 + math.log(c)) * idf[t]
    return vec


def _cosine(a, b):
    if not a or not b:
        return 0.0
    keys = set(a) & set(b)
    dot = sum(a[k] * b[k] for k in keys)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _get_tfidf_matrix(docs, scope, enhanced):
    """Return (idf, dvecs) for docs, cached until the session docs change.

    dvecs[i] is the TF-IDF vector for docs[i]. The heavy work (IDF + per-doc
    vectors, each expanding text ~2x) is done once per index change, not once
    per query.
    """
    key = (_CACHE["mtime"], scope, enhanced)
    if _TFIDF_CACHE["key"] == key and _TFIDF_CACHE["dvecs"] is not None:
        return _TFIDF_CACHE["idf"], _TFIDF_CACHE["dvecs"]

    idf = _build_idf(
        [{**d, "text": _expand_text(d["text"]) if enhanced else d["text"]} for d in docs]
    )
    dvecs = [_tfidf_vector(d["text"], idf, expand=enhanced) for d in docs]
    _TFIDF_CACHE["key"] = key
    _TFIDF_CACHE["idf"] = idf
    _TFIDF_CACHE["dvecs"] = dvecs
    return idf, dvecs


def semantic_search(query, scope="all", limit=25, facets=None, enhanced=True):
    """
    Rank sessions by TF-IDF similarity to query.
    enhanced=True uses synonym expansion + bigrams (local, no API).
    facets: dict with optional keys analyzed (bool), focus (str), project (str).
    """
    facets = facets or {}
    docs = _session_docs(scope)
    if not docs or len(query) < 2:
        return []

    idf, dvecs = _get_tfidf_matrix(docs, scope, enhanced)
    qvec = _tfidf_vector(query, idf, expand=enhanced)
    results = []
    for d, dvec in zip(docs, dvecs):
        score = _cosine(qvec, dvec)
        if score < 0.02:
            continue
        results.append({**d, "score": score})

    results.sort(key=lambda x: -x["score"])
    return results[:limit]


def similar_sessions(sid_full, scope="all", top_n=5):
    """Sessions most similar to sid_full by TF-IDF on prompt text."""
    docs = _session_docs(scope)
    target = next((d for d in docs if d["sid_full"] == sid_full or d["sid"] == sid_full[:8]), None)
    if not target:
        return []

    idf = _build_idf(docs)
    tvec = _tfidf_vector(target["text"], idf)
    ranked = []
    for d in docs:
        if d["sid_full"] == target["sid_full"]:
            continue
        score = _cosine(tvec, _tfidf_vector(d["text"], idf))
        if score > 0.05:
            ranked.append({**d, "score": score})
    ranked.sort(key=lambda x: -x["score"])
    return ranked[:top_n]


def recall_search(query, period="week", limit=25):
    """Search Done/Next/Holes bullets from refocus logs for a period."""
    try:
        import intel
    except ImportError:
        return []

    brain = os.path.join(DATA_DIR, "logs")
    if period == "today":
        recap = intel.build_period_recap(brain, days_back=0, days_span=1)
    elif period == "yesterday":
        recap = intel.build_period_recap(brain, days_back=1, days_span=1)
    else:
        recap = intel.build_period_recap(brain, days_back=0, days_span=7)

    docs = []
    for text in recap.get("done", []):
        docs.append({"text": text, "kind": "done"})
    for text in recap.get("carry_forward", []):
        docs.append({"text": text, "kind": "next"})
    for hole, count in recap.get("holes", []):
        docs.append({"text": hole, "kind": "hole", "count": count})

    q = (query or "").strip().lower()
    if len(q) < 2:
        return docs[:limit]

    scored = []
    for d in docs:
        text = d["text"].lower()
        if q in text:
            score = 2.0 + text.count(q) * 0.5
        else:
            qtoks = set(_tokenize(q))
            ttoks = set(_tokenize(text))
            overlap = len(qtoks & ttoks)
            if overlap == 0:
                continue
            score = overlap / max(len(qtoks), 1)
        scored.append({**d, "score": score})
    scored.sort(key=lambda x: -x["score"])
    return scored[:limit]


RECALL_PIN_QUERIES = ("pricing", "auth", "deploy", "customer", "fundraise")


def memory_search(query, scope="all", limit=30):
    """Unified search: decisions ledger + refocus recall + session semantic."""
    q = (query or "").strip()
    if len(q) < 2:
        return []

    rows = []
    try:
        import memory_store as ms
        for hit in ms.search_decisions(q, days=30, limit=15):
            rows.append({
                "source": "decision",
                "kind": "decision",
                "text": hit.get("text", ""),
                "sid_full": hit.get("sid", ""),
                "title": hit.get("title", ""),
                "date": hit.get("date", ""),
                "score": hit.get("score", 1.0),
            })
    except Exception:
        pass

    period = "today" if scope == "today" else "week"
    for hit in recall_search(q, period=period, limit=12):
        rows.append({
            "source": "recall",
            "kind": hit.get("kind", "done"),
            "text": hit.get("text", ""),
            "score": hit.get("score", 0.8),
            "count": hit.get("count"),
        })

    for hit in semantic_search(q, scope=scope if scope in ("today", "all") else "all", limit=10):
        rows.append({
            "source": "session",
            "kind": "session",
            "text": hit.get("text", "")[:200] or hit.get("sid_full", ""),
            "sid_full": hit.get("sid_full", ""),
            "title": hit.get("sid_full", "")[:8],
            "score": hit.get("score", 0.5) * 0.9,
        })

    try:
        import telemetry
        for hit in telemetry.search_captures(q, limit=8):
            rows.append({
                "source": "capture",
                "kind": "capture",
                "text": hit.get("snippet") or hit.get("text", ""),
                "sid_full": f"{hit.get('provider', 'ai')}-cap",
                "title": hit.get("window", "capture"),
                "score": 0.6,
                "provider": hit.get("provider"),
            })
    except Exception:
        pass

    rows.sort(key=lambda x: -x.get("score", 0))
    seen = set()
    out = []
    for r in rows:
        key = (r.get("source"), (r.get("text") or "")[:60])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out[:limit]
