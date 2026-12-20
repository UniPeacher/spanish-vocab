"""SQLite storage layer for PalabraHub Reader (RSS sources, articles, paragraphs, lookups)."""

from __future__ import annotations

import re
import sqlite3
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# Default curated Spanish RSS feeds (verified reachable from shanghai VPS on 2026-12-20)
DEFAULT_RSS_SOURCES: List[Dict[str, Any]] = [
    {
        "name": "BBC Mundo",
        "url": "https://feeds.bbci.co.uk/mundo/rss.xml",
        "site_type": "bbc_mundo",
        "category": "综合",
        "enabled": 1,
    },
    {
        "name": "DW Español",
        "url": "https://rss.dw.com/xml/rss-sp-all",
        "site_type": "generic",
        "category": "国际",
        "enabled": 1,
    },
    {
        "name": "France24 Español",
        "url": "https://www.france24.com/es/rss",
        "site_type": "generic",
        "category": "国际",
        "enabled": 0,  # Article pages return 403 from server egress; summary-only if manually enabled
    },
    {
        "name": "El País",
        "url": "https://feeds.elpais.com/mrss-s/pages/ep/site/elpais.com/portada",
        "site_type": "generic",
        "category": "综合",
        "enabled": 0,  # Some articles are paywalled; user can enable manually
    },
]

_TRACKING_PARAM_PREFIXES = ("utm_", "at_", "fbclid", "gclid", "mc_", "yclid")
_TRACKING_PARAM_EXACT = {"ref", "ocid", "s", "smid", "taid", "src", "cmpid", "xtor"}

_get_db: Optional[Callable[[], sqlite3.Connection]] = None
_normalize_key: Optional[Callable[[str], str]] = None


def configure_store(
    get_db_fn: Callable[[], sqlite3.Connection],
    normalize_key_fn: Callable[[str], str],
) -> None:
    global _get_db, _normalize_key
    _get_db = get_db_fn
    _normalize_key = normalize_key_fn


def _db() -> sqlite3.Connection:
    assert _get_db is not None, "reader_store not configured"
    return _get_db()


def _norm(text: str) -> str:
    if _normalize_key is not None:
        return _normalize_key(text)
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def canonicalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith("manual://"):
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw)
        scheme = parsed.scheme.lower()
        netloc = parsed.netloc.lower()
        path = parsed.path or "/"
        # Strip trailing slash unless root
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        kept = []
        for k, v in pairs:
            kl = k.lower()
            if kl in _TRACKING_PARAM_EXACT or any(kl.startswith(p) for p in _TRACKING_PARAM_PREFIXES):
                continue
            kept.append((k, v))
        query = urllib.parse.urlencode(sorted(kept))
        return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return raw


def init_reader_db() -> None:
    conn = _db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS rss_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            url TEXT NOT NULL UNIQUE,
            site_type TEXT NOT NULL DEFAULT 'auto',
            category TEXT NOT NULL DEFAULT '综合',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_fetched_at INTEGER NOT NULL DEFAULT 0,
            last_status TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER REFERENCES rss_sources(id) ON DELETE SET NULL,
            guid TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            title_zh TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            author TEXT NOT NULL DEFAULT '',
            published_at INTEGER NOT NULL DEFAULT 0,
            cover_image_url TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT 'es',
            word_count INTEGER NOT NULL DEFAULT 0,
            para_count INTEGER NOT NULL DEFAULT 0,
            fetch_mode TEXT NOT NULL DEFAULT 'full',
            read_progress_para INTEGER NOT NULL DEFAULT 0,
            is_read INTEGER NOT NULL DEFAULT 0,
            is_archived INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_articles_pub ON articles(published_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_articles_source ON articles(source_id, published_at DESC);

        CREATE TABLE IF NOT EXISTS article_paragraphs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
            para_idx INTEGER NOT NULL,
            block_type TEXT NOT NULL DEFAULT 'p',
            content_es TEXT NOT NULL DEFAULT '',
            translation_zh TEXT NOT NULL DEFAULT '',
            translation_model TEXT NOT NULL DEFAULT '',
            image_url TEXT NOT NULL DEFAULT '',
            image_caption TEXT NOT NULL DEFAULT '',
            translated_at INTEGER NOT NULL DEFAULT 0,
            UNIQUE(article_id, para_idx)
        );
        CREATE INDEX IF NOT EXISTS idx_para_article ON article_paragraphs(article_id, para_idx);

        CREATE TABLE IF NOT EXISTS article_word_lookups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
            para_idx INTEGER NOT NULL,
            surface_word TEXT NOT NULL,
            lemma_word TEXT NOT NULL,
            context_sentence TEXT NOT NULL DEFAULT '',
            context_meaning TEXT NOT NULL DEFAULT '',
            pos_in_context TEXT NOT NULL DEFAULT '',
            grammar_hint TEXT NOT NULL DEFAULT '',
            looked_up_at INTEGER NOT NULL,
            UNIQUE(article_id, para_idx, surface_word)
        );
        CREATE INDEX IF NOT EXISTS idx_awl_article ON article_word_lookups(article_id);
        """
    )

    # Idempotently extend favorites with optional source tracking
    fav_cols = {r[1] for r in conn.execute("PRAGMA table_info(favorites)").fetchall()}
    if "source_article_id" not in fav_cols:
        conn.execute("ALTER TABLE favorites ADD COLUMN source_article_id INTEGER")
    if "source_title" not in fav_cols:
        conn.execute("ALTER TABLE favorites ADD COLUMN source_title TEXT NOT NULL DEFAULT ''")

    # Seed default sources only when table is completely empty
    cnt = conn.execute("SELECT COUNT(*) FROM rss_sources").fetchone()[0]
    if cnt == 0:
        now = int(time.time())
        for src in DEFAULT_RSS_SOURCES:
            conn.execute(
                """
                INSERT OR IGNORE INTO rss_sources (name, url, site_type, category, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (src["name"], src["url"], src["site_type"], src["category"], src["enabled"], now),
            )
    conn.commit()


# ─────────── RSS Sources ───────────
def list_sources() -> List[Dict[str, Any]]:
    conn = _db()
    rows = conn.execute(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM articles a WHERE a.source_id = s.id AND a.is_archived = 0) AS article_count,
               (SELECT COUNT(*) FROM articles a WHERE a.source_id = s.id AND a.is_archived = 0 AND a.is_read = 0) AS unread_count
        FROM rss_sources s
        ORDER BY s.enabled DESC, s.id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_source(source_id: int) -> Optional[Dict[str, Any]]:
    row = _db().execute("SELECT * FROM rss_sources WHERE id = ?", (source_id,)).fetchone()
    return dict(row) if row else None


def create_source(name: str, url: str, site_type: str = "auto", category: str = "综合", enabled: int = 1) -> Dict[str, Any]:
    now = int(time.time())
    conn = _db()
    cur = conn.execute(
        """
        INSERT INTO rss_sources (name, url, site_type, category, enabled, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (name.strip(), url.strip(), site_type.strip() or "auto", category.strip() or "综合", 1 if enabled else 0, now),
    )
    conn.commit()
    return get_source(int(cur.lastrowid))  # type: ignore[return-value]


def update_source(source_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    allowed = {"name", "category", "enabled", "site_type"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return get_source(source_id)
    if "enabled" in updates:
        updates["enabled"] = 1 if updates["enabled"] else 0
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [source_id]
    conn = _db()
    conn.execute(f"UPDATE rss_sources SET {cols} WHERE id = ?", vals)
    conn.commit()
    return get_source(source_id)


def delete_source(source_id: int) -> bool:
    conn = _db()
    cur = conn.execute("DELETE FROM rss_sources WHERE id = ?", (source_id,))
    conn.commit()
    return cur.rowcount > 0


def mark_source_fetch(source_id: int, status: str, error: str = "") -> None:
    now = int(time.time())
    conn = _db()
    conn.execute(
        "UPDATE rss_sources SET last_fetched_at = ?, last_status = ?, last_error = ? WHERE id = ?",
        (now, status, (error or "")[:500], source_id),
    )
    conn.commit()


# ─────────── Articles & Paragraphs ───────────
def article_exists_by_url(url: str) -> Optional[int]:
    canon = canonicalize_url(url)
    row = _db().execute("SELECT id, fetch_mode FROM articles WHERE url = ?", (canon,)).fetchone()
    return int(row["id"]) if row else None


def get_article_row_by_url(url: str) -> Optional[Dict[str, Any]]:
    canon = canonicalize_url(url)
    row = _db().execute("SELECT * FROM articles WHERE url = ?", (canon,)).fetchone()
    return dict(row) if row else None


def upsert_article_with_paragraphs(
    *,
    url: str,
    title: str,
    paragraphs: List[Dict[str, Any]],
    source_id: Optional[int] = None,
    guid: str = "",
    summary: str = "",
    author: str = "",
    published_at: int = 0,
    cover_image_url: str = "",
    fetch_mode: str = "full",
    replace_paragraphs_if_better: bool = False,
) -> Tuple[int, bool]:
    """Insert or update an article. Returns (article_id, created_new)."""
    canon = canonicalize_url(url)
    now = int(time.time())
    pub_ts = int(published_at or now)
    text_paras = [p for p in paragraphs if p.get("block_type") in ("p", "h2", "quote") and (p.get("content_es") or "").strip()]
    word_count = sum(len(re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", p["content_es"])) for p in text_paras)
    para_count = len(text_paras)

    conn = _db()
    existing = conn.execute("SELECT id, fetch_mode, para_count FROM articles WHERE url = ?", (canon,)).fetchone()
    if existing:
        art_id = int(existing["id"])
        should_replace = (
            replace_paragraphs_if_better
            and existing["fetch_mode"] == "summary_only"
            and fetch_mode == "full"
            and para_count > int(existing["para_count"] or 0)
        )
        if should_replace:
            conn.execute("DELETE FROM article_paragraphs WHERE article_id = ?", (art_id,))
            _insert_paragraphs(conn, art_id, paragraphs)
            conn.execute(
                """
                UPDATE articles
                SET title = ?, summary = COALESCE(NULLIF(?, ''), summary),
                    author = COALESCE(NULLIF(?, ''), author),
                    cover_image_url = COALESCE(NULLIF(?, ''), cover_image_url),
                    word_count = ?, para_count = ?, fetch_mode = ?, updated_at = ?
                WHERE id = ?
                """,
                (title.strip(), summary.strip(), author.strip(), cover_image_url.strip(), word_count, para_count, fetch_mode, now, art_id),
            )
            conn.commit()
        return art_id, False

    cur = conn.execute(
        """
        INSERT INTO articles (
            source_id, guid, url, title, summary, author, published_at,
            cover_image_url, word_count, para_count, fetch_mode, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            source_id,
            guid.strip(),
            canon,
            title.strip(),
            summary.strip(),
            author.strip(),
            pub_ts,
            cover_image_url.strip(),
            word_count,
            para_count,
            fetch_mode,
            now,
            now,
        ),
    )
    art_id = int(cur.lastrowid)
    _insert_paragraphs(conn, art_id, paragraphs)
    conn.commit()
    return art_id, True


def _insert_paragraphs(conn: sqlite3.Connection, article_id: int, paragraphs: List[Dict[str, Any]]) -> None:
    idx = 0
    for p in paragraphs:
        btype = p.get("block_type") or "p"
        content = (p.get("content_es") or "").strip()
        img_url = (p.get("image_url") or "").strip()
        img_cap = (p.get("image_caption") or "").strip()
        if btype != "image" and not content:
            continue
        conn.execute(
            """
            INSERT OR IGNORE INTO article_paragraphs (
                article_id, para_idx, block_type, content_es, image_url, image_caption
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (article_id, idx, btype, content, img_url, img_cap),
        )
        idx += 1


def list_articles(
    *,
    source_id: Optional[int] = None,
    status: str = "all",
    q: str = "",
    limit: int = 40,
    offset: int = 0,
) -> Dict[str, Any]:
    where: List[str] = ["a.is_archived = 0"]
    params: List[Any] = []
    if source_id is not None:
        if source_id == 0:
            where.append("a.source_id IS NULL")
        else:
            where.append("a.source_id = ?")
            params.append(source_id)
    if status == "unread":
        where.append("a.is_read = 0")
    elif status == "read":
        where.append("a.is_read = 1")
    elif status == "archived":
        where[0] = "a.is_archived = 1"

    q_clean = (q or "").strip()
    if q_clean:
        like = f"%{q_clean}%"
        where.append("(a.title LIKE ? OR a.title_zh LIKE ? OR a.summary LIKE ?)")
        params.extend([like, like, like])

    where_sql = " AND ".join(where)
    conn = _db()
    total = conn.execute(f"SELECT COUNT(*) FROM articles a WHERE {where_sql}", params).fetchone()[0]
    rows = conn.execute(
        f"""
        SELECT a.id, a.source_id, COALESCE(s.name, '手动导入') AS source_name,
               a.url, a.title, a.title_zh, a.summary, a.author, a.published_at,
               a.cover_image_url, a.word_count, a.para_count, a.fetch_mode,
               a.read_progress_para, a.is_read, a.is_archived, a.created_at,
               (SELECT COUNT(*) FROM article_paragraphs p
                WHERE p.article_id = a.id AND p.block_type IN ('p','h2','quote')
                  AND p.translation_zh != '') AS translated_count,
               (SELECT COUNT(*) FROM article_word_lookups l
                WHERE l.article_id = a.id) AS lookup_count
        FROM articles a
        LEFT JOIN rss_sources s ON s.id = a.source_id
        WHERE {where_sql}
        ORDER BY a.published_at DESC, a.id DESC
        LIMIT ? OFFSET ?
        """,
        params + [limit, offset],
    ).fetchall()
    return {"items": [dict(r) for r in rows], "total": int(total)}


def get_article_detail(article_id: int) -> Optional[Dict[str, Any]]:
    conn = _db()
    art = conn.execute(
        """
        SELECT a.*, COALESCE(s.name, '手动导入') AS source_name
        FROM articles a
        LEFT JOIN rss_sources s ON s.id = a.source_id
        WHERE a.id = ?
        """,
        (article_id,),
    ).fetchone()
    if not art:
        return None
    paras = conn.execute(
        """
        SELECT para_idx, block_type, content_es, translation_zh, translation_model,
               image_url, image_caption, translated_at
        FROM article_paragraphs
        WHERE article_id = ?
        ORDER BY para_idx ASC
        """,
        (article_id,),
    ).fetchall()
    lookups = conn.execute(
        """
        SELECT para_idx, surface_word, lemma_word, context_meaning, pos_in_context, grammar_hint, looked_up_at
        FROM article_word_lookups
        WHERE article_id = ?
        ORDER BY looked_up_at DESC
        """,
        (article_id,),
    ).fetchall()
    data = dict(art)
    data["paragraphs"] = [dict(p) for p in paras]
    data["lookups"] = [dict(l) for l in lookups]
    data["translated_count"] = sum(
        1 for p in data["paragraphs"] if p["block_type"] in ("p", "h2", "quote") and p["translation_zh"]
    )
    data["translatable_count"] = sum(1 for p in data["paragraphs"] if p["block_type"] in ("p", "h2", "quote"))
    # Compute unique vocabulary & favorites overlap stats
    uniq_words: Set[str] = set()
    for p in data["paragraphs"]:
        if p["block_type"] in ("p", "h2", "quote"):
            for w in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", p["content_es"] or ""):
                if len(w) >= 2:
                    uniq_words.add(_norm(w))
    fav_set = get_favorite_words_set()
    data["unique_word_count"] = len(uniq_words)
    data["fav_hit_count"] = len(uniq_words & fav_set)
    data["lookup_count"] = len(data["lookups"])
    data["favorite_words"] = sorted(fav_set)
    return data


def get_favorite_words_set() -> Set[str]:
    rows = _db().execute("SELECT word FROM favorites").fetchall()
    out: Set[str] = set()
    for r in rows:
        w = (r["word"] or "").strip()
        if w:
            out.add(_norm(w))
    return out


def update_article_meta(article_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    allowed = {"read_progress_para", "is_read", "is_archived"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return get_article_detail(article_id)
    if "is_read" in updates:
        updates["is_read"] = 1 if updates["is_read"] else 0
    if "is_archived" in updates:
        updates["is_archived"] = 1 if updates["is_archived"] else 0
    updates["updated_at"] = int(time.time())
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [article_id]
    conn = _db()
    cur = conn.execute(f"UPDATE articles SET {cols} WHERE id = ?", vals)
    conn.commit()
    if cur.rowcount == 0:
        return None
    row = conn.execute("SELECT id, read_progress_para, is_read, is_archived, updated_at FROM articles WHERE id = ?", (article_id,)).fetchone()
    return dict(row) if row else None


def delete_article(article_id: int) -> bool:
    conn = _db()
    cur = conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))
    conn.commit()
    return cur.rowcount > 0


def get_paragraph(article_id: int, para_idx: int) -> Optional[Dict[str, Any]]:
    row = _db().execute(
        """
        SELECT p.*, a.title AS article_title, a.title_zh AS article_title_zh
        FROM article_paragraphs p
        JOIN articles a ON a.id = p.article_id
        WHERE p.article_id = ? AND p.para_idx = ?
        """,
        (article_id, para_idx),
    ).fetchone()
    return dict(row) if row else None


def get_prev_paragraph_text(article_id: int, para_idx: int) -> str:
    row = _db().execute(
        """
        SELECT content_es FROM article_paragraphs
        WHERE article_id = ? AND para_idx < ? AND block_type IN ('p','h2','quote')
        ORDER BY para_idx DESC LIMIT 1
        """,
        (article_id, para_idx),
    ).fetchone()
    if not row:
        return ""
    return (row["content_es"] or "")[-220:]


def save_paragraph_translation(article_id: int, para_idx: int, translation_zh: str, model: str) -> None:
    now = int(time.time())
    conn = _db()
    conn.execute(
        """
        UPDATE article_paragraphs
        SET translation_zh = ?, translation_model = ?, translated_at = ?
        WHERE article_id = ? AND para_idx = ?
        """,
        (translation_zh.strip(), model.strip(), now, article_id, para_idx),
    )
    conn.commit()


def save_title_translation(article_id: int, title_zh: str) -> None:
    conn = _db()
    conn.execute(
        "UPDATE articles SET title_zh = ?, updated_at = ? WHERE id = ?",
        (title_zh.strip(), int(time.time()), article_id),
    )
    conn.commit()


def get_untranslated_para_indices(article_id: int) -> List[int]:
    rows = _db().execute(
        """
        SELECT para_idx FROM article_paragraphs
        WHERE article_id = ? AND block_type IN ('p','h2','quote') AND translation_zh = ''
        ORDER BY para_idx ASC
        """,
        (article_id,),
    ).fetchall()
    return [int(r["para_idx"]) for r in rows]


def get_translation_counts(article_id: int) -> Dict[str, int]:
    row = _db().execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN translation_zh != '' THEN 1 ELSE 0 END) AS translated
        FROM article_paragraphs
        WHERE article_id = ? AND block_type IN ('p','h2','quote')
        """,
        (article_id,),
    ).fetchone()
    return {
        "total": int(row["total"] or 0),
        "translated": int(row["translated"] or 0),
    }


def get_word_lookup_cache(article_id: int, para_idx: int, surface_word: str) -> Optional[Dict[str, Any]]:
    row = _db().execute(
        """
        SELECT * FROM article_word_lookups
        WHERE article_id = ? AND para_idx = ? AND surface_word = ?
        """,
        (article_id, para_idx, _norm(surface_word)),
    ).fetchone()
    return dict(row) if row else None


def save_word_lookup(
    *,
    article_id: int,
    para_idx: int,
    surface_word: str,
    lemma_word: str,
    context_sentence: str = "",
    context_meaning: str = "",
    pos_in_context: str = "",
    grammar_hint: str = "",
) -> None:
    now = int(time.time())
    conn = _db()
    conn.execute(
        """
        INSERT INTO article_word_lookups (
            article_id, para_idx, surface_word, lemma_word,
            context_sentence, context_meaning, pos_in_context, grammar_hint, looked_up_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(article_id, para_idx, surface_word) DO UPDATE SET
            lemma_word = COALESCE(NULLIF(excluded.lemma_word, ''), article_word_lookups.lemma_word),
            context_sentence = COALESCE(NULLIF(excluded.context_sentence, ''), article_word_lookups.context_sentence),
            context_meaning = COALESCE(NULLIF(excluded.context_meaning, ''), article_word_lookups.context_meaning),
            pos_in_context = COALESCE(NULLIF(excluded.pos_in_context, ''), article_word_lookups.pos_in_context),
            grammar_hint = COALESCE(NULLIF(excluded.grammar_hint, ''), article_word_lookups.grammar_hint),
            looked_up_at = excluded.looked_up_at
        """,
        (
            article_id,
            para_idx,
            _norm(surface_word),
            _norm(lemma_word),
            (context_sentence or "")[:500],
            (context_meaning or "")[:200],
            (pos_in_context or "")[:60],
            (grammar_hint or "")[:200],
            now,
        ),
    )
    conn.commit()
