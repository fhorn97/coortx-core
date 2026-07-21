#!/usr/bin/env python3
"""
Coortx Core — Lightweight semantic search layer using TF-IDF vectors.

Finds sessions RELATED to a query even when exact words don't match,
by combining synonym expansion + TF-IDF cosine similarity against
the FTS5 search database.

No pip dependencies — pure Python + sqlite3.

NOTE: Requires search_index.py to be importable from the same package.
      Uses: _tokenize, _SYNONYMS, _build_idf, _tfidf_vector, _cosine

Usage:
    from semantic_search import semantic_search
    results = semantic_search("deploy")
    # Finds sessions about 'shipping to production' even without the word 'deploy'
"""
import math
import os
import sqlite3
import time
from collections import Counter

from .search_index import _tokenize, _SYNONYMS, _build_idf, _tfidf_vector, _cosine

# ---------------------------------------------------------------------------
# Path configuration — all paths derived from a single env-var-controlled root
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

# FTS5 database path (from thread_search_index)
DB_PATH = os.path.join(DATA_DIR, 'search.db')

# In-memory vector cache with TTL
_VECTOR_CACHE = {
    "docs": None,       # list of {sid, title, vector, mtime}
    "idf": None,        # idf dict
    "built_at": 0.0,    # timestamp of last build
}
_CACHE_TTL = 300  # 5 minutes


def _expand_query(text):
    """Expand query text with synonyms from _SYNONYMS dict."""
    tokens = _tokenize(text)
    expanded = list(tokens)
    # Add bigrams
    for i in range(len(tokens) - 1):
        expanded.append(tokens[i] + "_" + tokens[i + 1])
    # Synonym expansion
    for t in tokens:
        for syn in _SYNONYMS.get(t, []):
            expanded.append(syn)
    return " ".join(expanded)


def _load_docs_from_fts():
    """Read titles + first 2000 chars of content from the FTS5 database."""
    if not os.path.exists(DB_PATH):
        return []

    docs = []
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT f.sid, s.title, substr(f.content, 1, 2000) as content, s.mtime
            FROM session_fts f
            JOIN sessions s ON s.sid = f.sid
        """).fetchall()
        conn.close()

        for row in rows:
            title = row["title"] or ""
            content = row["content"] or ""
            # Combine title (weighted heavier) + content for indexing
            text = f"{title} {title} {title} {content}"
            docs.append({
                "sid": row["sid"],
                "title": title or row["sid"][:8],
                "text": text,
                "mtime": row["mtime"] or 0.0,
            })
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return []

    return docs


def _expand_doc_text(text):
    """Expand document text with synonyms for better recall."""
    tokens = _tokenize(text)
    expanded = list(tokens)
    # Add bigrams for phrases
    for i in range(len(tokens) - 1):
        expanded.append(tokens[i] + "_" + tokens[i + 1])
    # Light synonym expansion for docs (only add direct synonyms)
    for t in tokens:
        for syn in _SYNONYMS.get(t, []):
            expanded.append(syn)
    return " ".join(expanded)


def _ensure_vectors():
    """Build or return cached TF-IDF vectors for all sessions."""
    now = time.time()
    if (_VECTOR_CACHE["docs"] is not None
            and (now - _VECTOR_CACHE["built_at"]) < _CACHE_TTL):
        return _VECTOR_CACHE["docs"], _VECTOR_CACHE["idf"]

    raw_docs = _load_docs_from_fts()
    if not raw_docs:
        _VECTOR_CACHE["docs"] = []
        _VECTOR_CACHE["idf"] = {}
        _VECTOR_CACHE["built_at"] = now
        return [], {}

    # Expand all docs with synonyms for the IDF computation
    expanded_docs = []
    for d in raw_docs:
        expanded_docs.append({"text": _expand_doc_text(d["text"])})

    idf = _build_idf(expanded_docs)

    # Pre-compute vectors for each doc
    indexed_docs = []
    for d in raw_docs:
        expanded_text = _expand_doc_text(d["text"])
        vec = _tfidf_vector(expanded_text, idf)
        if vec:  # skip empty docs
            indexed_docs.append({
                "sid": d["sid"],
                "title": d["title"],
                "mtime": d["mtime"],
                "vector": vec,
            })

    _VECTOR_CACHE["docs"] = indexed_docs
    _VECTOR_CACHE["idf"] = idf
    _VECTOR_CACHE["built_at"] = now
    return indexed_docs, idf


def _relative_time(mtime):
    """Human-readable relative time string."""
    if not mtime:
        return ""
    diff = time.time() - mtime
    if diff < 60:
        return "just now"
    elif diff < 3600:
        return f"{int(diff / 60)}m ago"
    elif diff < 86400:
        return f"{int(diff / 3600)}h ago"
    elif diff < 604800:
        return f"{int(diff / 86400)}d ago"
    else:
        return f"{int(diff / 604800)}wk ago"


def semantic_search(query, limit=10):
    """
    Find sessions semantically related to query using TF-IDF + synonym expansion.

    Returns: [{sid, title, score, rel}]
        - sid: full session ID
        - title: session title
        - score: cosine similarity (0-1)
        - rel: human-readable relative time

    Example:
        semantic_search("deploy")
        # Also finds sessions mentioning 'ship', 'release', 'production'
    """
    if not query or len(query.strip()) < 2:
        return []

    docs, idf = _ensure_vectors()
    if not docs or not idf:
        return []

    # Expand query with synonyms + bigrams
    expanded_query = _expand_query(query)
    qvec = _tfidf_vector(expanded_query, idf)
    if not qvec:
        return []

    # Score each document
    scored = []
    for d in docs:
        score = _cosine(qvec, d["vector"])
        if score > 0.01:
            scored.append({
                "sid": d["sid"],
                "title": d["title"],
                "score": round(score, 4),
                "rel": _relative_time(d["mtime"]),
            })

    scored.sort(key=lambda x: -x["score"])
    return scored[:limit]


def invalidate_cache():
    """Force rebuild on next call (e.g., after indexing new sessions)."""
    _VECTOR_CACHE["docs"] = None
    _VECTOR_CACHE["idf"] = None
    _VECTOR_CACHE["built_at"] = 0.0


if __name__ == "__main__":
    import sys

    query = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else "deploy"
    print(f"  Semantic search: \"{query}\"\n")

    start = time.time()
    results = semantic_search(query, limit=10)
    elapsed = time.time() - start

    if not results:
        print("  No results (FTS5 index may not exist — run thread_search_index.py build)")
    else:
        for r in results:
            print(f"  [{r['sid'][:8]}] {r['score']:.3f} | {r['rel']:>7} | {r['title'][:60]}")
        print(f"\n  {len(results)} results in {elapsed*1000:.0f}ms")
