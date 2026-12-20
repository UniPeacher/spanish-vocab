import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError, field_validator

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass

try:
    import h2  # noqa: F401

    _HTTP2_AVAILABLE = True
except ImportError:
    _HTTP2_AVAILABLE = False

logger = logging.getLogger("palabrahub")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ─────────── Spanish Linguistic Engine ───────────
try:
    import spanish_engine as _spanish_engine_mod
    from spanish_engine import (
        analyze_phonetics,
        conjugate_verb,
        guess_inflected_verb,
        is_accent_minimal_pair,
        strip_accents_es,
    )

    _ENGINE_LOADED = True
except ImportError as _eng_err:
    _spanish_engine_mod = None
    logger.warning("spanish_engine not importable (%s); using minimal fallback", _eng_err)
    _ENGINE_LOADED = False

    def strip_accents_es(text: str) -> str:
        s = unicodedata.normalize("NFC", text or "")
        s = s.replace("ñ", "\x00n").replace("Ñ", "\x00N")
        nfkd = unicodedata.normalize("NFKD", s)
        out = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
        return out.replace("\x00n", "ñ").replace("\x00N", "Ñ")

    def is_accent_minimal_pair(word_lower: str) -> bool:
        return False

    def conjugate_verb(infinitive: str) -> Optional[Dict[str, Any]]:
        return None

    def guess_inflected_verb(word: str) -> Optional[Dict[str, Any]]:
        return None

    def analyze_phonetics(word: str) -> Dict[str, str]:
        return {"syllables": "", "phonetic": ""}


# ─────────── Paths & Runtime Config ───────────
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "palabrahub.db"
TTS_DIR = DATA_DIR / "tts"
TTS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_API_KEY = os.getenv("AI_API_KEY", "").strip()
DEFAULT_BASE_URL = os.getenv("AI_BASE_URL", "https://api.deepseek.com/v1").strip().rstrip("/")
DEFAULT_MODEL = os.getenv("AI_MODEL", "cn:glm-5.3-flash").strip()
FALLBACK_MODEL = os.getenv("AI_FALLBACK_MODEL", "lite@qoder").strip()
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "30.0"))

MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9._:@/\-]{1,80}$")
MODELS_CACHE: Dict[str, Any] = {"ts": 0.0, "items": []}
MODELS_CACHE_TTL = 600.0
RUNTIME_MODELS_CACHE: Optional[Dict[str, str]] = None
RUNTIME_MODELS_LOCK = threading.Lock()

THINKING_DISABLE_KEYWORDS = ("glm", "qwen", "deepseek", "minimax", "flash", "lite")
MODEL_PARAM_CAPS: Dict[str, bool] = {}  # model_lower -> supports thinking-disable params

# ─────────── Background Tasks Registry ───────────
BG_TASKS: set = set()


def _spawn_bg_task(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    BG_TASKS.add(task)
    task.add_done_callback(BG_TASKS.discard)
    return task


# ─────────── TTS Priority Lanes & Disk Cache ───────────
TTS_VOICES = {
    "es-ES": "es-ES-ElviraNeural",
    "es-MX": "es-MX-DaliaNeural",
}
TTS_LOCKS: Dict[str, asyncio.Lock] = {}
TTS_INTERACTIVE_SEM = asyncio.Semaphore(4)
TTS_BG_SEM = asyncio.Semaphore(1)
TTS_BG_QUEUE_MAX = 60
TTS_BG_QUEUE: Optional[asyncio.Queue] = None
TTS_BG_QUEUED_KEYS: set = set()
TTS_BG_WORKER_TASK: Optional[asyncio.Task] = None


def _sweep_stale_tts_tmp() -> None:
    try:
        removed = 0
        for p in TTS_DIR.glob("*.tmp"):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        if removed:
            logger.info("Removed %d stale TTS temp files", removed)
    except Exception as e:
        logger.warning("Failed sweeping TTS temp files: %s", e)


def _tts_key_and_path(text: str, accent: str = "es-ES") -> Tuple[str, str, str, Path]:
    clean = re.sub(r"\s+", " ", text or "").strip()
    voice = TTS_VOICES.get(accent, TTS_VOICES["es-ES"])
    digest = hashlib.sha256(f"{voice}|{clean}".encode("utf-8")).hexdigest()[:32]
    return clean, voice, digest, TTS_DIR / f"{digest}.mp3"


def _evict_unlocked_tts_locks() -> None:
    if len(TTS_LOCKS) <= 500:
        return
    to_remove = [k for k, lk in TTS_LOCKS.items() if not lk.locked()]
    for k in to_remove[: max(1, len(TTS_LOCKS) - 250)]:
        TTS_LOCKS.pop(k, None)


async def _ensure_tts_file(text: str, accent: str = "es-ES", background: bool = False) -> Optional[Path]:
    clean, voice, digest, mp3_path = _tts_key_and_path(text, accent)
    if not clean or clean == "-" or len(clean) > 240:
        return None
    if mp3_path.exists() and mp3_path.stat().st_size > 200:
        return mp3_path

    lock = TTS_LOCKS.setdefault(digest, asyncio.Lock())
    sem = TTS_BG_SEM if background else TTS_INTERACTIVE_SEM
    async with lock:
        if mp3_path.exists() and mp3_path.stat().st_size > 200:
            return mp3_path
        tmp_path = TTS_DIR / f"{digest}.{os.getpid()}.{id(lock)}.tmp"
        async with sem:
            try:
                import edge_tts

                comm = edge_tts.Communicate(clean, voice)
                await asyncio.wait_for(comm.save(str(tmp_path)), timeout=15.0)
                if not tmp_path.exists() or tmp_path.stat().st_size < 200:
                    raise RuntimeError("Empty TTS output")
                os.replace(tmp_path, mp3_path)
                return mp3_path
            except Exception as e:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                logger.warning("TTS synthesis failed for %.40s: %s", clean, e)
                return None
            finally:
                _evict_unlocked_tts_locks()


def _enqueue_tts_bg(text: str, accent: str = "es-ES") -> bool:
    if TTS_BG_QUEUE is None:
        return False
    clean, _voice, digest, mp3_path = _tts_key_and_path(text, accent)
    if not clean or clean == "-" or len(clean) > 240:
        return False
    if digest in TTS_BG_QUEUED_KEYS:
        return False
    if mp3_path.exists() and mp3_path.stat().st_size > 200:
        return False
    try:
        TTS_BG_QUEUE.put_nowait((clean, accent, digest))
        TTS_BG_QUEUED_KEYS.add(digest)
        return True
    except asyncio.QueueFull:
        return False


async def _tts_bg_worker() -> None:
    assert TTS_BG_QUEUE is not None
    while True:
        clean, accent, digest = await TTS_BG_QUEUE.get()
        try:
            await _ensure_tts_file(clean, accent, background=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Background TTS worker error: %s", e)
        finally:
            TTS_BG_QUEUED_KEYS.discard(digest)
            TTS_BG_QUEUE.task_done()


def _schedule_word_tts_warm(data: Dict[str, Any]) -> None:
    """Enqueue headword, examples, and key verb forms into bounded background TTS lane."""
    if not data or data.get("valid") is False:
        return
    texts: List[str] = []
    w = str(data.get("word") or "").strip()
    if w:
        texts.append(w)
    for ex in (data.get("examples") or [])[:3]:
        if isinstance(ex, dict) and ex.get("es"):
            texts.append(str(ex["es"]).strip())
    conj = data.get("conjugation")
    if data.get("is_verb") and isinstance(conj, dict):
        for k in ("gerundio", "participio", "compound_example"):
            v = str(conj.get(k) or "").strip()
            if v and v not in ("-", "null"):
                texts.append(v)
        tenses = conj.get("tenses") or {}
        if isinstance(tenses, dict):
            for f in (tenses.get("presente") or [])[:6]:
                fs = str(f or "").strip()
                if fs and fs != "-":
                    texts.append(fs)
    seen = set()
    for t in texts:
        k = t.lower()
        if t and k not in seen:
            seen.add(k)
            _enqueue_tts_bg(t, "es-ES")


# ─────────── Prompts (Ultra-Compact Dual-Lane) ───────────
SYSTEM_PROMPT_CORE = (
    "你是西班牙语核心词典引擎。输入可能是西语词/变位/短语、拼写错误或中文词。"
    "只输出紧凑单行JSON（无Markdown、无缩进、无多余空格）。\n"
    "规则：\n"
    "1.合法西语词/变位/短语：valid=true，word填小写原形（名词不带冠词）；非原形时is_inflected=true且inflection_note简述语法形式，否则is_inflected=false且inflection_note=null。\n"
    "2.拼写错误/乱码/不存在的词：valid=false，did_you_mean给2-4个最接近的合法西语词，其余留空/[]/null。\n"
    "3.中文输入：valid=true，word填最地道西语对应原形，usage_note写\"中文反查：原输入\"。\n"
    "4.cefr_level为A1-C2；chinese_definitions给1-4个核心义项；examples给2-3句（每句≤16词）。音标和音节由系统自动生成，无需输出。\n"
    "5.严格保证á,é,í,ó,ú,ü,ñ准确；字符串值内严禁出现英文双引号\"，引用请用「」或单引号。\n"
    '键结构：{"valid":true,"word":"hablar","is_verb":true,"part_of_speech":"v.intr.","gender":null,"cefr_level":"A1","chinese_definitions":[{"meaning":"说话","context":"hablar con/de"}],"is_inflected":true,"inflection_note":"hablar现在时yo","usage_note":null,"examples":[{"es":"Hablo español cada día.","zh":"我每天说西班牙语。","scene":"日常对话"}],"did_you_mean":[]}'
)

SYSTEM_PROMPT_DEEP = (
    "你是西班牙语词源与词汇网络引擎。根据输入词（若有“原形参考”则以其为准），"
    "只输出紧凑单行JSON（无Markdown、无缩进、无多余空格）。\n"
    "规则：\n"
    "1.word填与分析对象一致的小写原形。\n"
    "2.english_cognates只填真实语言学同源词，无则[]，严禁凑数。\n"
    "3.false_friends仅在确有英西易混淆假朋友词时填写，否则[]。\n"
    "4.word_family给2-4个高频同词根词；synonyms、antonyms各0-3个。\n"
    "5.动词verb_note给极简提示（如「o→ue词干变化」或「常接a+inf.」），非动词填null。\n"
    '6.明显非合法西语词/乱码时返回：{"word":"","etymology_and_roots":null,"english_cognates":[],"false_friends":[],"word_family":[],"synonyms":[],"antonyms":[],"verb_note":null}\n'
    "7.严格保证á,é,í,ó,ú,ü,ñ准确；字符串值内严禁出现英文双引号\"，引用请用「」或单引号。\n"
    '键结构：{"word":"hablar","etymology_and_roots":{"origin":"拉丁语fabulari","prefix":{"part":null,"meaning":""},"root":{"part":"fabula-","meaning":"谈话/故事"},"suffix":{"part":"-ar","meaning":"动词后缀"},"memory_tip":"画面感强的一句口诀"},"english_cognates":[{"english_word":"fable","meaning_zh":"寓言","relation":"同源fabulari"}],"false_friends":[{"english_word":"易混词","warning":"简短警示"}],"word_family":[{"word":"habla","pos":"f.","meaning":"语言"}],"synonyms":["charlar"],"antonyms":["callar"],"verb_note":"规则-ar动词"}'
)


# ─────────── Strict Validation Models ───────────
class DefinitionItem(BaseModel):
    meaning: str = Field(..., min_length=1, max_length=200)
    context: str = Field(default="", max_length=240)


class ExampleItem(BaseModel):
    es: str = Field(..., min_length=1, max_length=300)
    zh: str = Field(default="", max_length=300)
    scene: str = Field(default="", max_length=60)


class RootPart(BaseModel):
    part: Optional[str] = None
    meaning: str = ""


class EtymologyInfo(BaseModel):
    origin: str = ""
    prefix: Optional[RootPart] = None
    root: Optional[RootPart] = None
    suffix: Optional[RootPart] = None
    memory_tip: str = ""


class CognateItem(BaseModel):
    english_word: str = Field(..., min_length=1, max_length=100)
    meaning_zh: str = ""
    relation: str = ""


class FalseFriendItem(BaseModel):
    english_word: str = Field(..., min_length=1, max_length=100)
    warning: str = ""


class WordFamilyItem(BaseModel):
    word: str = Field(..., min_length=1, max_length=100)
    pos: str = ""
    meaning: str = ""


class VocabEntry(BaseModel):
    valid: bool = True
    did_you_mean: List[str] = Field(default_factory=list)
    word: str = Field(..., min_length=1, max_length=100)
    input_word: str = ""
    is_inflected: bool = False
    inflection_note: Optional[str] = None
    phonetic: str = ""
    syllables: str = ""
    part_of_speech: str = ""
    gender: Optional[str] = None
    cefr_level: str = ""
    is_verb: bool = False
    chinese_definitions: List[DefinitionItem] = Field(..., min_length=1, max_length=12)
    usage_note: Optional[str] = None
    examples: List[ExampleItem] = Field(default_factory=list)
    etymology_and_roots: Optional[EtymologyInfo] = None
    english_cognates: List[CognateItem] = Field(default_factory=list)
    false_friends: List[FalseFriendItem] = Field(default_factory=list)
    word_family: List[WordFamilyItem] = Field(default_factory=list)
    synonyms: List[str] = Field(default_factory=list)
    antonyms: List[str] = Field(default_factory=list)
    conjugation: Optional[Dict[str, Any]] = None

    @field_validator("word")
    @classmethod
    def _strip_word(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("word cannot be empty")
        return s

    @field_validator("chinese_definitions")
    @classmethod
    def _non_empty_meanings(cls, v: List[DefinitionItem]) -> List[DefinitionItem]:
        cleaned = [d for d in v if d.meaning.strip()]
        if not cleaned:
            raise ValueError("chinese_definitions cannot be empty")
        return cleaned


# ─────────── Normalization & SQL Helpers ───────────
def normalize_key(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", (text or "").strip().lower()))


def strip_accents(text: str) -> str:
    return strip_accents_es(text)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ─────────── Thread-Local Persistent SQLite ───────────
_DB_LOCAL = threading.local()
_DB_CONNS: List[sqlite3.Connection] = []
_DB_CONNS_LOCK = threading.Lock()
_DB_GEN = 0


def _sql_es_norm(val: Any) -> str:
    if not val:
        return ""
    return strip_accents_es(normalize_key(str(val)))


def _sql_py_lower(val: Any) -> str:
    if not val:
        return ""
    return normalize_key(str(val))


def get_db() -> sqlite3.Connection:
    conn: Optional[sqlite3.Connection] = getattr(_DB_LOCAL, "conn", None)
    gen: int = getattr(_DB_LOCAL, "gen", -1)
    if conn is not None and gen == _DB_GEN:
        return conn
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA cache_size=-2000")
    conn.create_function("es_norm", 1, _sql_es_norm, deterministic=True)
    conn.create_function("py_lower", 1, _sql_py_lower, deterministic=True)
    _DB_LOCAL.conn = conn
    _DB_LOCAL.gen = _DB_GEN
    with _DB_CONNS_LOCK:
        _DB_CONNS.append(conn)
    return conn


def _close_all_db_conns() -> None:
    global _DB_GEN
    with _DB_CONNS_LOCK:
        _DB_GEN += 1
        conns = list(_DB_CONNS)
        _DB_CONNS.clear()
    for c in conns:
        try:
            c.close()
        except Exception:
            pass
    if hasattr(_DB_LOCAL, "conn"):
        delattr(_DB_LOCAL, "conn")
    if hasattr(_DB_LOCAL, "gen"):
        delattr(_DB_LOCAL, "gen")


def _cleanup_invalid_cache_rows(conn: sqlite3.Connection) -> int:
    """Remove previously cached invalid/empty-definition entries on startup."""
    bad_keys: List[str] = []
    rows = conn.execute("SELECT cache_key, meaning, data_json FROM vocab_cache").fetchall()
    for r in rows:
        ck = r["cache_key"]
        if not str(r["meaning"] or "").strip():
            bad_keys.append(ck)
            continue
        try:
            obj = json.loads(r["data_json"])
        except Exception:
            bad_keys.append(ck)
            continue
        if not isinstance(obj, dict):
            bad_keys.append(ck)
            continue
        if obj.get("valid") is False:
            bad_keys.append(ck)
            continue
        defs = obj.get("chinese_definitions")
        if not isinstance(defs, list) or not defs:
            bad_keys.append(ck)
            continue
        has_valid_meaning = any(isinstance(d, dict) and str(d.get("meaning") or "").strip() for d in defs)
        if not has_valid_meaning:
            bad_keys.append(ck)
    if bad_keys:
        conn.executemany("DELETE FROM vocab_cache WHERE cache_key = ?", [(k,) for k in bad_keys])
        conn.commit()
        logger.info("Cleaned %d invalid/empty vocab_cache rows on startup", len(bad_keys))
    return len(bad_keys)


def init_db() -> None:
    conn = get_db()
    # Set WAL journal mode once during initialization
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS vocab_cache (
            cache_key TEXT PRIMARY KEY,
            ascii_key TEXT NOT NULL,
            lemma_key TEXT NOT NULL,
            word TEXT NOT NULL,
            meaning TEXT NOT NULL DEFAULT '',
            part_of_speech TEXT NOT NULL DEFAULT '',
            cefr_level TEXT NOT NULL DEFAULT '',
            is_verb INTEGER NOT NULL DEFAULT 0,
            data_json TEXT NOT NULL,
            model TEXT NOT NULL DEFAULT '',
            hit_count INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cache_ascii ON vocab_cache(ascii_key);
        CREATE INDEX IF NOT EXISTS idx_cache_lemma ON vocab_cache(lemma_key);
        CREATE INDEX IF NOT EXISTS idx_cache_updated ON vocab_cache(updated_at DESC);

        CREATE TABLE IF NOT EXISTS history (
            word TEXT PRIMARY KEY,
            query_word TEXT NOT NULL DEFAULT '',
            meaning TEXT NOT NULL DEFAULT '',
            part_of_speech TEXT NOT NULL DEFAULT '',
            cefr_level TEXT NOT NULL DEFAULT '',
            is_verb INTEGER NOT NULL DEFAULT 0,
            lookup_count INTEGER NOT NULL DEFAULT 1,
            last_looked_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_history_time ON history(last_looked_at DESC);

        CREATE TABLE IF NOT EXISTS favorites (
            word TEXT PRIMARY KEY,
            meaning TEXT NOT NULL DEFAULT '',
            part_of_speech TEXT NOT NULL DEFAULT '',
            cefr_level TEXT NOT NULL DEFAULT '',
            phonetic TEXT NOT NULL DEFAULT '',
            memory_tip TEXT NOT NULL DEFAULT '',
            example_es TEXT NOT NULL DEFAULT '',
            example_zh TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            mastery INTEGER NOT NULL DEFAULT 0,
            review_count INTEGER NOT NULL DEFAULT 0,
            ease REAL NOT NULL DEFAULT 2.5,
            interval_days INTEGER NOT NULL DEFAULT 0,
            next_review_at INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_fav_mastery ON favorites(mastery, next_review_at);
        CREATE INDEX IF NOT EXISTS idx_fav_updated ON favorites(updated_at DESC);

        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    _cleanup_invalid_cache_rows(conn)


# ─────────── Runtime Model Settings Cache ───────────
def get_runtime_models() -> Dict[str, str]:
    global RUNTIME_MODELS_CACHE
    with RUNTIME_MODELS_LOCK:
        if RUNTIME_MODELS_CACHE is not None:
            return dict(RUNTIME_MODELS_CACHE)
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('active_model', 'fallback_model')"
        ).fetchall()
        kv = {r["key"]: r["value"] for r in rows}
    except Exception:
        kv = {}
    active = kv.get("active_model", "").strip() or DEFAULT_MODEL
    fallback = kv["fallback_model"].strip() if "fallback_model" in kv else FALLBACK_MODEL
    res = {"model": active, "fallback_model": fallback}
    with RUNTIME_MODELS_LOCK:
        RUNTIME_MODELS_CACHE = dict(res)
    return res


def set_runtime_setting(key: str, value: str) -> None:
    global RUNTIME_MODELS_CACHE
    now = int(time.time())
    conn = get_db()
    conn.execute(
        """
        INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value, now),
    )
    conn.commit()
    with RUNTIME_MODELS_LOCK:
        RUNTIME_MODELS_CACHE = None


# ─────────── Tier 1 LRU Cache + Decoupled Hit Counter ───────────
LRU_CACHE_MAX = 256
LRU_CACHE: OrderedDict[str, Dict[str, Any]] = OrderedDict()
LRU_LOCK = threading.Lock()

_HIT_COUNTS: Dict[str, int] = {}
_HIT_LOCK = threading.Lock()


def _record_cache_hit(cache_key: str) -> int:
    with _HIT_LOCK:
        cnt = _HIT_COUNTS.get(cache_key, 0) + 1
        _HIT_COUNTS[cache_key] = cnt
        return cnt


def _flush_hit_counts() -> None:
    with _HIT_LOCK:
        if not _HIT_COUNTS:
            return
        pending = list(_HIT_COUNTS.items())
        _HIT_COUNTS.clear()
    try:
        conn = get_db()
        conn.executemany(
            "UPDATE vocab_cache SET hit_count = hit_count + ? WHERE cache_key = ?",
            [(delta, ck) for ck, delta in pending],
        )
        conn.commit()
    except Exception:
        logger.exception("Failed flushing cache hit counts")


async def _hit_flush_loop() -> None:
    while True:
        await asyncio.sleep(30.0)
        try:
            await asyncio.to_thread(_flush_hit_counts)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("hit flush loop error")


def _lru_get(key: str) -> Optional[Dict[str, Any]]:
    with LRU_LOCK:
        entry = LRU_CACHE.get(key)
        if entry is None:
            return None
        LRU_CACHE.move_to_end(key)
        return entry


def _lru_put(key: str, entry: Dict[str, Any], overwrite: bool = True) -> None:
    with LRU_LOCK:
        if not overwrite and key in LRU_CACHE:
            return
        if overwrite:
            # Invalidate any unaccented alias entries pointing to the same canonical cache_key
            stale_aliases = [
                k for k, v in LRU_CACHE.items()
                if k != key and v.get("cache_key") == entry.get("cache_key")
            ]
            for ak in stale_aliases:
                LRU_CACHE.pop(ak, None)
        LRU_CACHE[key] = entry
        LRU_CACHE.move_to_end(key)
        while len(LRU_CACHE) > LRU_CACHE_MAX:
            LRU_CACHE.popitem(last=False)


def _extract_summary(data: Dict[str, Any]) -> Dict[str, Any]:
    defs = data.get("chinese_definitions") or []
    first_meaning = ""
    if isinstance(defs, list) and defs and isinstance(defs[0], dict):
        first_meaning = str(defs[0].get("meaning", "")).strip()
    examples = data.get("examples") or []
    ex_es = ex_zh = ""
    if isinstance(examples, list) and examples and isinstance(examples[0], dict):
        ex_es = str(examples[0].get("es", "")).strip()
        ex_zh = str(examples[0].get("zh", "")).strip()
    roots = data.get("etymology_and_roots") or {}
    tip = str(roots.get("memory_tip", "")).strip() if isinstance(roots, dict) else ""
    return {
        "word": str(data.get("word", "")).strip(),
        "meaning": first_meaning,
        "part_of_speech": str(data.get("part_of_speech", "")).strip(),
        "cefr_level": str(data.get("cefr_level", "") or "").strip(),
        "phonetic": str(data.get("phonetic", "") or "").strip(),
        "is_verb": 1 if data.get("is_verb") else 0,
        "memory_tip": tip,
        "example_es": ex_es,
        "example_zh": ex_zh,
    }


def _validate_for_cache(data: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        return None
    if data.get("valid") is False:
        return None
    try:
        validated = VocabEntry.model_validate(data)
        return validated.model_dump()
    except ValidationError as e:
        logger.warning("AI response failed VocabEntry validation; skip cache: %s", e.errors()[:2])
        return None


def cache_get(raw_query: str) -> Optional[Dict[str, Any]]:
    key = normalize_key(raw_query)
    if not key:
        return None
    ascii_key = strip_accents_es(key)

    # Tier 1: In-memory LRU (exact normalized key)
    lru_entry = _lru_get(key)
    if lru_entry is not None:
        delta = _record_cache_hit(lru_entry["cache_key"])
        return {
            "data": lru_entry["data"],
            "model": lru_entry["model"],
            "hit_count": lru_entry["hit_count"] + delta,
            "updated_at": lru_entry["updated_at"],
            "tier": "memory",
        }

    # Tier 2: SQLite
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT cache_key, ascii_key, lemma_key, data_json, model, hit_count, updated_at "
            "FROM vocab_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()

        if not row and key == ascii_key and not is_accent_minimal_pair(key):
            candidates = conn.execute(
                "SELECT cache_key, ascii_key, lemma_key, data_json, model, hit_count, updated_at "
                "FROM vocab_cache WHERE lemma_key = ? OR ascii_key = ? "
                "ORDER BY CASE WHEN cache_key = lemma_key THEN 0 ELSE 1 END, updated_at DESC LIMIT 12",
                (key, ascii_key),
            ).fetchall()
            # Prefer exact lemma match first if unambiguous
            exact_lemma = [r for r in candidates if r["lemma_key"] == key]
            if len({r["lemma_key"] for r in exact_lemma}) == 1:
                row = exact_lemma[0]
            else:
                safe_ascii = [
                    r for r in candidates if r["ascii_key"] == ascii_key and not is_accent_minimal_pair(r["ascii_key"])
                ]
                distinct_lemmas = {r["lemma_key"] for r in safe_ascii}
                if len(distinct_lemmas) == 1:
                    row = safe_ascii[0]

        if not row:
            return None

        data = json.loads(row["data_json"])
        if not isinstance(data, dict) or data.get("valid") is False:
            return None
        defs = data.get("chinese_definitions")
        if not isinstance(defs, list) or not defs:
            return None

        entry = {
            "cache_key": row["cache_key"],
            "data": data,
            "model": row["model"] or DEFAULT_MODEL,
            "hit_count": int(row["hit_count"]),
            "updated_at": int(row["updated_at"]),
        }
        _lru_put(row["cache_key"], entry, overwrite=True)
        if key != row["cache_key"] and not is_accent_minimal_pair(key):
            _lru_put(key, entry, overwrite=False)

        delta = _record_cache_hit(row["cache_key"])
        return {
            "data": data,
            "model": entry["model"],
            "hit_count": entry["hit_count"] + delta,
            "updated_at": entry["updated_at"],
            "tier": "sqlite",
        }
    except Exception:
        logger.exception("SQLite cache_get failed")
        return None


def cache_put(raw_query: str, data: Dict[str, Any], model: str) -> None:
    validated = _validate_for_cache(data)
    if validated is None:
        return
    key = normalize_key(raw_query)
    lemma_word = validated["word"]
    lemma_key = normalize_key(lemma_word)
    ascii_key = strip_accents_es(key)
    summary = _extract_summary(validated)
    now = int(time.time())
    payload_str = json.dumps(validated, ensure_ascii=False)

    # Canonical clean lemma copy (never let inflected metadata pollute lemma entry)
    lemma_copy = dict(validated)
    lemma_copy["input_word"] = lemma_word
    lemma_copy["is_inflected"] = False
    lemma_copy["inflection_note"] = None
    lemma_payload_str = json.dumps(lemma_copy, ensure_ascii=False)

    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO vocab_cache (
                cache_key, ascii_key, lemma_key, word, meaning, part_of_speech,
                cefr_level, is_verb, data_json, model, hit_count, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                ascii_key=excluded.ascii_key,
                lemma_key=excluded.lemma_key,
                word=excluded.word,
                meaning=excluded.meaning,
                part_of_speech=excluded.part_of_speech,
                cefr_level=excluded.cefr_level,
                is_verb=excluded.is_verb,
                data_json=excluded.data_json,
                model=excluded.model,
                updated_at=excluded.updated_at
            """,
            (
                key,
                ascii_key,
                lemma_key,
                summary["word"],
                summary["meaning"],
                summary["part_of_speech"],
                summary["cefr_level"],
                summary["is_verb"],
                payload_str,
                model,
                now,
                now,
            ),
        )

        # Store clean lemma alias without overwriting an existing canonical entry
        if lemma_key and lemma_key != key:
            conn.execute(
                """
                INSERT INTO vocab_cache (
                    cache_key, ascii_key, lemma_key, word, meaning, part_of_speech,
                    cefr_level, is_verb, data_json, model, hit_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(cache_key) DO NOTHING
                """,
                (
                    lemma_key,
                    strip_accents_es(lemma_key),
                    lemma_key,
                    summary["word"],
                    summary["meaning"],
                    summary["part_of_speech"],
                    summary["cefr_level"],
                    summary["is_verb"],
                    lemma_payload_str,
                    model,
                    now,
                    now,
                ),
            )
        conn.commit()

        entry = {
            "cache_key": key,
            "data": validated,
            "model": model,
            "hit_count": 1,
            "updated_at": now,
        }
        _lru_put(key, entry, overwrite=True)

        if lemma_key and lemma_key != key:
            lemma_entry = {
                "cache_key": lemma_key,
                "data": lemma_copy,
                "model": model,
                "hit_count": 1,
                "updated_at": now,
            }
            _lru_put(lemma_key, lemma_entry, overwrite=False)
    except Exception:
        logger.exception("SQLite cache_put failed")


def record_history(query_word: str, data: Dict[str, Any]) -> None:
    if not data or data.get("valid") is False:
        return
    summary = _extract_summary(data)
    if not summary["word"] or not summary["meaning"]:
        return
    now = int(time.time())
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO history (word, query_word, meaning, part_of_speech, cefr_level, is_verb, lookup_count, last_looked_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(word) DO UPDATE SET
                query_word=excluded.query_word,
                meaning=excluded.meaning,
                part_of_speech=excluded.part_of_speech,
                cefr_level=excluded.cefr_level,
                is_verb=excluded.is_verb,
                lookup_count=history.lookup_count + 1,
                last_looked_at=excluded.last_looked_at
            """,
            (
                summary["word"],
                query_word.strip(),
                summary["meaning"],
                summary["part_of_speech"],
                summary["cefr_level"],
                summary["is_verb"],
                now,
            ),
        )
        conn.commit()
    except Exception:
        logger.exception("record_history failed")


def is_favorite(word: str) -> bool:
    if not word:
        return False
    conn = get_db()
    row = conn.execute(
        "SELECT 1 FROM favorites WHERE py_lower(word) = ? LIMIT 1",
        (normalize_key(word),),
    ).fetchone()
    return row is not None


# ─────────── AI Payload, Thinking-Disable & JSON Parsing ───────────
def _parse_ai_json(raw_content: str) -> Dict[str, Any]:
    text = (raw_content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        candidate = text[start : end + 1] if (start != -1 and end > start) else text
        # Repair trailing commas and raw control chars
        repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
        repaired = re.sub(r"[\x00-\x1f]", " ", repaired)
        try:
            parsed = json.loads(repaired)
        except json.JSONDecodeError:
            # Repair unescaped ASCII double quotes inside JSON string values (e.g. 拉丁语"说")
            chars = list(repaired)
            in_str = False
            esc = False
            n = len(chars)
            for idx in range(n):
                ch = chars[idx]
                if esc:
                    esc = False
                    continue
                if ch == "\\":
                    esc = True
                    continue
                if ch == '"':
                    if not in_str:
                        in_str = True
                    else:
                        # Look ahead past whitespace for valid JSON delimiter after closing quote
                        j = idx + 1
                        while j < n and chars[j] in " \t\r\n":
                            j += 1
                        if j >= n or chars[j] in ",:}]":
                            in_str = False
                        else:
                            chars[idx] = "「"
            parsed = json.loads("".join(chars))
    if not isinstance(parsed, dict):
        raise ValueError("AI 返回的不是 JSON 对象")
    return parsed


def _should_disable_thinking(model: str) -> bool:
    ml = model.lower()
    if ml in MODEL_PARAM_CAPS:
        return MODEL_PARAM_CAPS[ml]
    return any(kw in ml for kw in THINKING_DISABLE_KEYWORDS)


def _remember_thinking_unsupported(model: str) -> None:
    ml = model.lower()
    if len(MODEL_PARAM_CAPS) >= 200 and ml not in MODEL_PARAM_CAPS:
        MODEL_PARAM_CAPS.clear()
    MODEL_PARAM_CAPS[ml] = False
    logger.info("Disabled thinking-disable params for model %s after 400/422", model)


def _build_lane_payload(
    system_prompt: str,
    user_prompt: str,
    model: str,
    max_tokens: int,
    temperature: float,
    stream: bool,
    with_thinking_disable: bool,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    if with_thinking_disable:
        payload["thinking"] = {"type": "disabled"}
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if stream:
        payload["stream"] = True
    return payload


class _IncrementalJSONExtractor:
    """O(N) cursor-tracking extractor for completed top-level JSON fields."""

    def __init__(self) -> None:
        self._buf: List[str] = []
        self._joined: str = ""
        self._started: bool = False
        self._cursor: int = 0
        self._done: bool = False
        self.total_chars: int = 0
        self.emitted_keys: set = set()

    def feed(self, chunk: str) -> None:
        if chunk:
            self._buf.append(chunk)
            self.total_chars += len(chunk)

    def get_text(self) -> str:
        if self._buf:
            self._joined += "".join(self._buf)
            self._buf.clear()
        return self._joined

    def poll_new_fields(self) -> Dict[str, Any]:
        if self._done:
            return {}
        s = self.get_text()
        n = len(s)
        if not self._started:
            brace = s.find("{", self._cursor)
            if brace == -1:
                self._cursor = n
                return {}
            self._started = True
            self._cursor = brace + 1

        new_fields: Dict[str, Any] = {}
        i = self._cursor

        def skip_ws(pos: int) -> int:
            while pos < n and s[pos] in " \t\r\n":
                pos += 1
            return pos

        def read_str_end(pos: int) -> int:
            pos += 1
            esc = False
            while pos < n:
                ch = s[pos]
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    return pos + 1
                pos += 1
            return -1

        while i < n:
            field_start = skip_ws(i)
            if field_start >= n:
                break
            if s[field_start] == "}":
                self._done = True
                self._cursor = field_start + 1
                break
            if s[field_start] == ",":
                i = field_start + 1
                self._cursor = i
                continue
            if s[field_start] != '"':
                break

            k_end = read_str_end(field_start)
            if k_end == -1:
                break
            try:
                key = json.loads(s[field_start:k_end])
            except Exception:
                break

            p = skip_ws(k_end)
            if p >= n or s[p] != ":":
                break
            p = skip_ws(p + 1)
            if p >= n:
                break

            val_start = p
            ch = s[p]
            val_end = -1
            if ch == '"':
                val_end = read_str_end(p)
            elif ch in "{[":
                depth = 0
                pos = p
                while pos < n:
                    c = s[pos]
                    if c == '"':
                        end_s = read_str_end(pos)
                        if end_s == -1:
                            break
                        pos = end_s
                        continue
                    if c in "{[":
                        depth += 1
                    elif c in "}]":
                        depth -= 1
                        if depth == 0:
                            val_end = pos + 1
                            break
                    pos += 1
            else:
                pos = p
                while pos < n and s[pos] not in ",} \t\r\n":
                    pos += 1
                after = skip_ws(pos)
                if after >= n or s[after] not in ",}":
                    break
                val_end = pos

            if val_end == -1:
                break
            try:
                val = json.loads(s[val_start:val_end])
            except Exception:
                break

            if key not in self.emitted_keys:
                self.emitted_keys.add(key)
                new_fields[key] = val

            i = skip_ws(val_end)
            if i < n and s[i] == ",":
                i += 1
            self._cursor = i

        return new_fields


# ─────────── Data Normalization & Post-Validation Guard ───────────
def _clean_str_list(val: Any, limit: int = 8) -> List[str]:
    if not isinstance(val, list):
        return []
    out: List[str] = []
    seen = set()
    for item in val:
        s = str(item or "").strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
            if len(out) >= limit:
                break
    return out


def _clean_definitions(val: Any) -> List[Dict[str, str]]:
    if not isinstance(val, list):
        return []
    out: List[Dict[str, str]] = []
    for item in val[:8]:
        if isinstance(item, dict):
            meaning = str(item.get("meaning") or "").strip()
            if meaning:
                out.append({"meaning": meaning[:200], "context": str(item.get("context") or "").strip()[:240]})
    return out


def _clean_examples(val: Any) -> List[Dict[str, str]]:
    if not isinstance(val, list):
        return []
    out: List[Dict[str, str]] = []
    for item in val[:5]:
        if isinstance(item, dict):
            es = str(item.get("es") or "").strip()
            if es:
                out.append(
                    {
                        "es": es[:300],
                        "zh": str(item.get("zh") or "").strip()[:300],
                        "scene": str(item.get("scene") or "").strip()[:60],
                    }
                )
    return out


def _clean_etymology(val: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(val, dict):
        return None

    def _part(p: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(p, dict):
            return None
        raw_part = p.get("part")
        part_s = str(raw_part).strip() if raw_part is not None else ""
        if not part_s or part_s.lower() == "null":
            part_val = None
        else:
            part_val = part_s
        return {"part": part_val, "meaning": str(p.get("meaning") or "").strip()}

    return {
        "origin": str(val.get("origin") or "").strip(),
        "prefix": _part(val.get("prefix")),
        "root": _part(val.get("root")),
        "suffix": _part(val.get("suffix")),
        "memory_tip": str(val.get("memory_tip") or "").strip(),
    }


def _clean_cognates(val: Any) -> List[Dict[str, str]]:
    if not isinstance(val, list):
        return []
    out: List[Dict[str, str]] = []
    for item in val[:6]:
        if isinstance(item, dict):
            ew = str(item.get("english_word") or "").strip()
            if ew:
                out.append(
                    {
                        "english_word": ew[:100],
                        "meaning_zh": str(item.get("meaning_zh") or "").strip(),
                        "relation": str(item.get("relation") or "").strip(),
                    }
                )
    return out


def _clean_false_friends(val: Any) -> List[Dict[str, str]]:
    if not isinstance(val, list):
        return []
    out: List[Dict[str, str]] = []
    for item in val[:6]:
        if isinstance(item, dict):
            ew = str(item.get("english_word") or "").strip()
            warn = str(item.get("warning") or "").strip()
            if ew and warn:
                out.append({"english_word": ew[:100], "warning": warn})
    return out


def _clean_word_family(val: Any) -> List[Dict[str, str]]:
    if not isinstance(val, list):
        return []
    out: List[Dict[str, str]] = []
    for item in val[:8]:
        if isinstance(item, dict):
            w = str(item.get("word") or "").strip()
            if w:
                out.append(
                    {
                        "word": w[:100],
                        "pos": str(item.get("pos") or "").strip(),
                        "meaning": str(item.get("meaning") or "").strip(),
                    }
                )
    return out


def _is_valid_ipa(ipa: str) -> bool:
    s = (ipa or "").strip()
    return len(s) >= 3 and ("/" in s or "[" in s)


def _is_valid_syllables(syl: str) -> bool:
    s = (syl or "").strip()
    return bool(s) and any(ch.isalpha() for ch in s) and len(s) <= 120


def _merge_and_enrich(
    raw_query: str,
    lane_a: Dict[str, Any],
    lane_b: Optional[Dict[str, Any]],
    pre_conj: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if lane_a.get("valid") is False:
        return {
            "valid": False,
            "input_word": raw_query,
            "word": raw_query,
            "did_you_mean": _clean_str_list(lane_a.get("did_you_mean"), limit=5),
        }

    lemma = str(lane_a.get("word") or "").strip() or raw_query
    is_inflected = bool(lane_a.get("is_inflected"))
    inflection_note = str(lane_a.get("inflection_note")).strip() if (is_inflected and lane_a.get("inflection_note")) else None
    if inflection_note and inflection_note.lower() == "null":
        inflection_note = None
    if not is_inflected:
        inflection_note = None

    phonetic = str(lane_a.get("phonetic") or "").strip()
    syllables = str(lane_a.get("syllables") or "").strip()
    if not _is_valid_ipa(phonetic) or not _is_valid_syllables(syllables):
        ph = analyze_phonetics(lemma) or {}
        if not _is_valid_ipa(phonetic) and ph.get("phonetic"):
            phonetic = str(ph["phonetic"]).strip()
        if not _is_valid_syllables(syllables) and ph.get("syllables"):
            syllables = str(ph["syllables"]).strip()

    is_verb = bool(lane_a.get("is_verb"))
    gender_raw = lane_a.get("gender")
    gender = str(gender_raw).strip() if gender_raw is not None and str(gender_raw).strip().lower() not in ("", "null") else None
    usage_raw = lane_a.get("usage_note")
    usage_note = str(usage_raw).strip() if usage_raw is not None and str(usage_raw).strip().lower() not in ("", "null") else None

    lb = lane_b if isinstance(lane_b, dict) else {}
    verb_note_raw = lb.get("verb_note")
    verb_note = str(verb_note_raw).strip() if verb_note_raw is not None and str(verb_note_raw).strip().lower() not in ("", "null") else None

    conjugation: Optional[Dict[str, Any]] = None
    if is_verb:
        conj = pre_conj or conjugate_verb(lemma.lower())
        if isinstance(conj, dict):
            conjugation = dict(conj)
            if verb_note:
                existing_note = str(conjugation.get("notes") or "").strip()
                if not existing_note:
                    conjugation["notes"] = verb_note
                elif verb_note not in existing_note and len(verb_note) <= 60:
                    conjugation["notes"] = f"{existing_note} · {verb_note}"
        elif verb_note:
            usage_note = f"{usage_note}；{verb_note}" if usage_note else verb_note

    return {
        "valid": True,
        "did_you_mean": [],
        "word": lemma,
        "input_word": str(lane_a.get("input_word") or "").strip() or raw_query,
        "is_inflected": is_inflected,
        "inflection_note": inflection_note,
        "phonetic": phonetic,
        "syllables": syllables,
        "part_of_speech": str(lane_a.get("part_of_speech") or "").strip(),
        "gender": gender,
        "cefr_level": str(lane_a.get("cefr_level") or "").strip(),
        "is_verb": is_verb,
        "chinese_definitions": _clean_definitions(lane_a.get("chinese_definitions")),
        "usage_note": usage_note,
        "examples": _clean_examples(lane_a.get("examples")),
        "etymology_and_roots": _clean_etymology(lb.get("etymology_and_roots")),
        "english_cognates": _clean_cognates(lb.get("english_cognates")),
        "false_friends": _clean_false_friends(lb.get("false_friends")),
        "word_family": _clean_word_family(lb.get("word_family")),
        "synonyms": _clean_str_list(lb.get("synonyms"), limit=5),
        "antonyms": _clean_str_list(lb.get("antonyms"), limit=5),
        "conjugation": conjugation,
    }


# ─────────── Dual-Lane Upstream Execution & Inflight Broadcast ───────────
HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _key_fingerprint(api_key: str, using_server_key: bool) -> str:
    if using_server_key:
        return "srv"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


class _InflightJob:
    def __init__(self, key: str, model: str) -> None:
        self.key = key
        self.model = model
        self.events: List[Tuple[str, Dict[str, Any]]] = []
        self.subscribers: List[asyncio.Queue] = []
        self.waiters: int = 0
        self.done_event = asyncio.Event()
        self.cancelled: bool = False
        self.result: Optional[Dict[str, Any]] = None
        self.used_model: str = model
        self.error: Optional[str] = None
        self.error_status: int = 502
        self.task: Optional[asyncio.Task] = None

    def publish(self, event: str, payload: Dict[str, Any]) -> None:
        if len(self.events) < 200:
            self.events.append((event, payload))
        for q in list(self.subscribers):
            try:
                q.put_nowait((event, payload))
            except asyncio.QueueFull:
                pass

    def close_subscribers(self) -> None:
        for q in list(self.subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self.subscribers.clear()


INFLIGHT_JOBS: Dict[str, _InflightJob] = {}
INFLIGHT_LOCK = asyncio.Lock()


async def _fetch_lane_nonstream(
    system_prompt: str,
    user_prompt: str,
    api_key: str,
    candidates: List[str],
    max_tokens: int,
    temperature: float,
) -> Tuple[Optional[Dict[str, Any]], str]:
    assert HTTP_CLIENT is not None
    for mdl in candidates:
        use_think_disable = _should_disable_thinking(mdl)
        for attempt_td in ([True, False] if use_think_disable else [False]):
            try:
                resp = await HTTP_CLIENT.post(
                    f"{DEFAULT_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=_build_lane_payload(
                        system_prompt,
                        user_prompt,
                        model=mdl,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        stream=False,
                        with_thinking_disable=attempt_td,
                    ),
                )
                if resp.status_code in (400, 422) and attempt_td:
                    _remember_thinking_unsupported(mdl)
                    continue
                if resp.status_code != 200:
                    logger.warning("Non-stream lane (%s) returned %s: %s", mdl, resp.status_code, resp.text[:240])
                    break
                raw_content = resp.json()["choices"][0]["message"]["content"]
                return _parse_ai_json(raw_content), mdl
            except asyncio.CancelledError:
                raise
            except (json.JSONDecodeError, ValueError) as e:
                logger.warning("Non-stream lane (%s) JSON error: %s", mdl, e)
                break
            except httpx.TimeoutException:
                logger.warning("Non-stream lane (%s) timed out", mdl)
                break
            except Exception as e:
                logger.warning("Non-stream lane (%s) error: %s", mdl, e)
                break
    return None, candidates[0] if candidates else DEFAULT_MODEL


async def _stream_lane(
    lane_name: str,
    system_prompt: str,
    user_prompt: str,
    api_key: str,
    candidates: List[str],
    max_tokens: int,
    temperature: float,
    on_fields,
    on_progress,
    on_state,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Stream one lane with automatic 400/422 param retry & immediate fallback_model switch."""
    assert HTTP_CLIENT is not None
    extractor = _IncrementalJSONExtractor()
    for mdl in candidates:
        use_think_disable = _should_disable_thinking(mdl)
        for attempt_td in ([True, False] if use_think_disable else [False]):
            extractor = _IncrementalJSONExtractor()
            on_state(lane_name, "streaming")
            stream_failed = False
            try:
                async with HTTP_CLIENT.stream(
                    "POST",
                    f"{DEFAULT_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=_build_lane_payload(
                        system_prompt,
                        user_prompt,
                        model=mdl,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        stream=True,
                        with_thinking_disable=attempt_td,
                    ),
                ) as resp:
                    if resp.status_code in (400, 422) and attempt_td:
                        await resp.aread()
                        _remember_thinking_unsupported(mdl)
                        continue
                    if resp.status_code != 200:
                        body = await resp.aread()
                        logger.warning("Lane %s (%s) HTTP %s: %s", lane_name, mdl, resp.status_code, body[:240])
                        stream_failed = True
                    else:
                        last_poll = time.perf_counter()
                        async for line in resp.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if raw == "[DONE]":
                                break
                            try:
                                obj = json.loads(raw)
                                delta_txt = obj["choices"][0].get("delta", {}).get("content", "")
                            except Exception:
                                continue
                            if not delta_txt:
                                continue
                            extractor.feed(delta_txt)
                            now = time.perf_counter()
                            if now - last_poll >= 0.06:
                                last_poll = now
                                new_fields = extractor.poll_new_fields()
                                if new_fields:
                                    should_stop = on_fields(lane_name, new_fields, extractor.total_chars, mdl)
                                    if should_stop:
                                        parsed = _parse_safe_partial(extractor.get_text())
                                        on_state(lane_name, "done")
                                        return parsed, mdl
                                else:
                                    on_progress(lane_name, extractor.total_chars)

                if not stream_failed:
                    final_fields = extractor.poll_new_fields()
                    if final_fields:
                        on_fields(lane_name, final_fields, extractor.total_chars, mdl)
                    full_text = extractor.get_text().strip()
                    if full_text:
                        parsed = _parse_ai_json(full_text)
                        on_state(lane_name, "done")
                        return parsed, mdl
                    logger.warning("Lane %s (%s) returned empty content", lane_name, mdl)
            except asyncio.CancelledError:
                on_state(lane_name, "cancelled")
                raise
            except (json.JSONDecodeError, ValueError) as e:
                logger.warning("Lane %s (%s) JSON parse failed: %s", lane_name, mdl, e)
            except httpx.TimeoutException:
                logger.warning("Lane %s (%s) timed out", lane_name, mdl)
            except Exception as e:
                logger.warning("Lane %s (%s) stream error: %s", lane_name, mdl, e)
            # Move straight to fallback_model instead of retrying the dead primary
            break

    on_state(lane_name, "error")
    return None, candidates[0] if candidates else DEFAULT_MODEL


def _parse_safe_partial(text: str) -> Dict[str, Any]:
    try:
        return _parse_ai_json(text)
    except Exception:
        ext = _IncrementalJSONExtractor()
        ext.feed(text)
        return ext.poll_new_fields()


async def _run_dual_lane_job(
    job: _InflightJob,
    word: str,
    api_key: str,
    using_server_key: bool,
    primary_model: str,
    fallback_model: str,
) -> None:
    t0 = time.perf_counter()
    candidates = [primary_model]
    if fallback_model and fallback_model != primary_model:
        candidates.append(fallback_model)

    lanes_state: Dict[str, str] = {"core": "connecting", "deep": "connecting"}
    core_accum: Dict[str, Any] = {}
    deep_buffer: Dict[str, Any] = {}
    phonetics_injected = False
    conj_injected = False
    pre_conj: Optional[Dict[str, Any]] = None
    typo_detected = False
    last_progress_emit = 0.0
    lane_chars = {"core": 0, "deep": 0}
    used_model_holder = [primary_model]

    # Pre-check deterministic verb inflection hint so Lane B locks onto exact lemma from t=0
    guess_hint = guess_inflected_verb(word)
    hint_lemma = ""
    if isinstance(guess_hint, dict) and not guess_hint.get("ambiguous") and guess_hint.get("lemma"):
        hint_lemma = str(guess_hint["lemma"]).strip()

    user_prompt_a = f"解析西班牙语词汇：{word}"
    if hint_lemma:
        user_prompt_b = f"目标词汇：{hint_lemma}"
    else:
        user_prompt_b = f"目标词汇：{word}"

    job.publish("stage", {"phase": "connecting", "message": f"正在并行连接 {primary_model}..."})

    lane_b_task_ref: List[Optional[asyncio.Task]] = [None]

    def on_state(lane: str, state: str) -> None:
        lanes_state[lane] = state

    def on_progress(lane: str, chars: int) -> None:
        nonlocal last_progress_emit
        lane_chars[lane] = chars
        now = time.perf_counter()
        if now - last_progress_emit >= 0.25:
            last_progress_emit = now
            job.publish(
                "progress",
                {
                    "chars": lane_chars["core"] + lane_chars["deep"],
                    "lanes": dict(lanes_state),
                    "elapsed_ms": round((now - t0) * 1000),
                },
            )

    def on_fields(lane: str, new_fields: Dict[str, Any], chars: int, mdl: str) -> bool:
        nonlocal phonetics_injected, conj_injected, pre_conj, typo_detected
        lane_chars[lane] = chars
        used_model_holder[0] = mdl

        if lane == "core":
            delta = dict(new_fields)
            core_accum.update(new_fields)

            # Instant typo short-circuit: cancel Lane B immediately
            if core_accum.get("valid") is False:
                if not typo_detected:
                    typo_detected = True
                    deep_buffer.clear()
                    t_b = lane_b_task_ref[0]
                    if t_b is not None and not t_b.done():
                        t_b.cancel()
                        lanes_state["deep"] = "cancelled"
                delta.setdefault("input_word", word)
                job.publish(
                    "partial",
                    {
                        "delta": delta,
                        "new_keys": list(delta.keys()),
                        "lanes": dict(lanes_state),
                        "chars": lane_chars["core"] + lane_chars["deep"],
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        "model": mdl,
                    },
                )
                return "did_you_mean" in core_accum

            # Instant deterministic RAE phonetics/syllables injection as soon as word arrives
            if (
                not phonetics_injected
                and core_accum.get("valid", True) is not False
                and core_accum.get("word")
            ):
                lemma_try = str(core_accum["word"]).strip().lower()
                ph = analyze_phonetics(lemma_try)
                delta.setdefault("input_word", word)
                if ph.get("phonetic") and not core_accum.get("phonetic"):
                    delta["phonetic"] = ph["phonetic"]
                    core_accum["phonetic"] = ph["phonetic"]
                if ph.get("syllables") and not core_accum.get("syllables"):
                    delta["syllables"] = ph["syllables"]
                    core_accum["syllables"] = ph["syllables"]
                phonetics_injected = True
                # Flush any buffered Lane B fields once Core confirms a valid word
                if deep_buffer:
                    for bk, bv in deep_buffer.items():
                        if bk not in delta:
                            delta[bk] = bv
                    deep_buffer.clear()

            # Instant deterministic conjugation injection when word + is_verb:true arrive
            if (
                not conj_injected
                and core_accum.get("valid", True) is not False
                and core_accum.get("is_verb") is True
                and core_accum.get("word")
            ):
                lemma_try = str(core_accum["word"]).strip().lower()
                conj = conjugate_verb(lemma_try)
                if conj:
                    pre_conj = conj
                    delta["conjugation"] = conj
                    conj_injected = True

            job.publish(
                "partial",
                {
                    "delta": delta,
                    "new_keys": list(delta.keys()),
                    "lanes": dict(lanes_state),
                    "chars": lane_chars["core"] + lane_chars["deep"],
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                    "model": mdl,
                },
            )
            return False

        # Lane B: omit "word" so Lane B can never flicker/overwrite Lane A's canonical headword
        if typo_detected:
            return True
        delta_b = {k: v for k, v in new_fields.items() if k != "word"}
        if not delta_b:
            return False
        # Gate Lane B emission until Core confirms a valid word so typos never flash stray deep fields
        if not core_accum.get("word") or core_accum.get("valid") is False:
            deep_buffer.update(delta_b)
            return False
        job.publish(
            "partial",
            {
                "delta": delta_b,
                "new_keys": list(delta_b.keys()),
                "lanes": dict(lanes_state),
                "chars": lane_chars["core"] + lane_chars["deep"],
                "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                "model": mdl,
            },
        )
        return False

    lane_a_task = asyncio.create_task(
        _stream_lane(
            "core",
            SYSTEM_PROMPT_CORE,
            user_prompt_a,
            api_key,
            candidates,
            max_tokens=720,
            temperature=0.15,
            on_fields=on_fields,
            on_progress=on_progress,
            on_state=on_state,
        )
    )
    lane_b_task = asyncio.create_task(
        _stream_lane(
            "deep",
            SYSTEM_PROMPT_DEEP,
            user_prompt_b,
            api_key,
            candidates,
            max_tokens=760,
            temperature=0.2,
            on_fields=on_fields,
            on_progress=on_progress,
            on_state=on_state,
        )
    )
    lane_b_task_ref[0] = lane_b_task

    try:
        lane_a, used_model_a = await lane_a_task
        if lane_a is None:
            if not lane_b_task.done():
                lane_b_task.cancel()
            await asyncio.gather(lane_b_task, return_exceptions=True)
            job.error = "AI 服务暂时不可用或返回格式异常，请稍后重试"
            job.error_status = 502
            job.publish("error", {"detail": job.error})
            return

        # Typo short-circuit: do NOT cache, do NOT record history
        if lane_a.get("valid") is False:
            if not lane_b_task.done():
                lane_b_task.cancel()
            await asyncio.gather(lane_b_task, return_exceptions=True)
            typo_result = _merge_and_enrich(word, lane_a, None)
            job.result = typo_result
            job.used_model = used_model_a
            return

        # Await Lane B result
        lane_b: Optional[Dict[str, Any]] = None
        used_model_b = used_model_a
        try:
            lane_b, used_model_b = await lane_b_task
        except asyncio.CancelledError:
            lane_b = None
        except Exception as e:
            logger.warning("Lane B failed: %s", e)
            lane_b = None

        # Consistency guard: only re-run Lane B if it returned a genuinely mismatched lemma (or Chinese reverse lookup)
        lemma = str(lane_a.get("word") or "").strip()
        lane_b_word = str(lane_b.get("word") or "").strip() if isinstance(lane_b, dict) else ""
        is_cjk_input = not bool(re.search(r"[a-zA-ZáéíóúüñÁÉÍÓÚÜÑ]", word))
        need_rerun = bool(lemma) and (
            (isinstance(lane_b, dict) and lane_b_word and normalize_key(lane_b_word) != normalize_key(lemma))
            or (isinstance(lane_b, dict) and not lane_b_word and is_cjk_input)
        )
        if need_rerun:
            logger.info("Lane B lemma mismatch (%r vs %r); re-running Lane B once", lane_b_word, lemma)
            rerun_candidates = [used_model_b] + [c for c in candidates if c != used_model_b]
            rerun_b, _ = await _fetch_lane_nonstream(
                SYSTEM_PROMPT_DEEP,
                f"目标词汇：{lemma}",
                api_key,
                rerun_candidates,
                max_tokens=760,
                temperature=0.2,
            )
            if isinstance(rerun_b, dict) and normalize_key(str(rerun_b.get("word") or "")) == normalize_key(lemma):
                lane_b = rerun_b
            else:
                logger.warning("Lane B rerun failed or still mismatched for %r; discarding mismatched deep data", lemma)
                lane_b = None
        elif isinstance(lane_b, dict) and lane_b_word and normalize_key(lane_b_word) != normalize_key(lemma):
            lane_b = None

        merged = _merge_and_enrich(word, lane_a, lane_b, pre_conj=pre_conj)
        job.result = merged
        job.used_model = used_model_a

        # Cache only when valid, server-key, Lane B returned data, and passes strict Pydantic validation
        if using_server_key and lane_b is not None:
            await asyncio.to_thread(cache_put, word, merged, used_model_a)
        await asyncio.to_thread(record_history, word, merged)
        _schedule_word_tts_warm(merged)

    except asyncio.CancelledError:
        for t in (lane_a_task, lane_b_task):
            if not t.done():
                t.cancel()
        raise
    except Exception:
        logger.exception("Dual-lane job crashed for %s", word)
        for t in (lane_a_task, lane_b_task):
            if not t.done():
                t.cancel()
        job.error = "服务处理异常，请稍后重试"
        job.error_status = 500
        job.publish("error", {"detail": job.error})
    finally:
        job.done_event.set()
        job.close_subscribers()
        async with INFLIGHT_LOCK:
            if INFLIGHT_JOBS.get(job.key) is job:
                INFLIGHT_JOBS.pop(job.key, None)


async def _acquire_inflight_job(
    word: str,
    api_key: str,
    using_server_key: bool,
    primary_model: str,
    fallback_model: str,
    for_stream: bool,
) -> Tuple[_InflightJob, bool, Optional[asyncio.Queue]]:
    fp = _key_fingerprint(api_key, using_server_key)
    job_key = f"{normalize_key(word)}|{fp}|{primary_model}"

    async with INFLIGHT_LOCK:
        existing = INFLIGHT_JOBS.get(job_key)
        if (
            existing is not None
            and not existing.cancelled
            and not existing.done_event.is_set()
            and (existing.task is None or not existing.task.cancelled())
        ):
            q: Optional[asyncio.Queue] = None
            if for_stream:
                q = asyncio.Queue(maxsize=256)
                for ev in existing.events:
                    try:
                        q.put_nowait(ev)
                    except asyncio.QueueFull:
                        break
                existing.subscribers.append(q)
            else:
                existing.waiters += 1
            return existing, False, q

        job = _InflightJob(job_key, primary_model)
        q = asyncio.Queue(maxsize=256) if for_stream else None
        if q is not None:
            job.subscribers.append(q)
        else:
            job.waiters += 1
        INFLIGHT_JOBS[job_key] = job
        job.task = asyncio.create_task(
            _run_dual_lane_job(job, word, api_key, using_server_key, primary_model, fallback_model)
        )
        return job, True, q


# ─────────── Startup & Lifespan ───────────
async def _warm_upstream() -> None:
    if not HTTP_CLIENT or not DEFAULT_BASE_URL:
        return
    try:
        origin = re.match(r"^(https?://[^/]+)", DEFAULT_BASE_URL)
        target = f"{origin.group(1)}/health" if origin else DEFAULT_BASE_URL
        await HTTP_CLIENT.get(target, timeout=6.0)
        logger.info("Upstream keep-alive warmed: %s", target)
    except Exception as e:
        logger.info("Upstream warm-up skipped: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT, TTS_BG_QUEUE, TTS_BG_WORKER_TASK
    import reader_store
    init_db()
    reader_store.configure_store(get_db, normalize_key)
    reader_store.init_reader_db()
    _sweep_stale_tts_tmp()
    limits = httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=120.0)
    timeout = httpx.Timeout(connect=6.0, read=25.0, write=10.0, pool=5.0)
    HTTP_CLIENT = httpx.AsyncClient(timeout=timeout, limits=limits, follow_redirects=True, http2=_HTTP2_AVAILABLE)

    TTS_BG_QUEUE = asyncio.Queue(maxsize=TTS_BG_QUEUE_MAX)
    TTS_BG_WORKER_TASK = _spawn_bg_task(_tts_bg_worker())
    hit_flusher_task = _spawn_bg_task(_hit_flush_loop())
    _spawn_bg_task(_warm_upstream())

    try:
        yield
    finally:
        for task in (hit_flusher_task, TTS_BG_WORKER_TASK):
            if task is not None and not task.done():
                task.cancel()
        if BG_TASKS:
            for t in list(BG_TASKS):
                if not t.done():
                    t.cancel()
            await asyncio.gather(*list(BG_TASKS), return_exceptions=True)
        await asyncio.to_thread(_flush_hit_counts)
        if HTTP_CLIENT is not None:
            await HTTP_CLIENT.aclose()
            HTTP_CLIENT = None
        _close_all_db_conns()


app = FastAPI(title="PalabraHub v3", lifespan=lifespan)


@app.middleware("http")
async def cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith(".html") or path.endswith(".webmanifest") or path.endswith("sw.js") or path.endswith("reader.js") or path.endswith("reader.css"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    elif path.endswith(".woff2") or path.endswith("tailwind-3.4.16.js") or path.endswith(".svg"):
        response.headers["Cache-Control"] = "public, max-age=2592000, immutable"
    return response


# ─────────── Request Models ───────────
class LookupRequest(BaseModel):
    word: str = Field(..., min_length=1, max_length=100)
    api_key: Optional[str] = Field(default=None, max_length=200)
    force: bool = False


class SettingsUpdate(BaseModel):
    model: str = Field(..., min_length=1, max_length=80)
    fallback_model: Optional[str] = Field(default="", max_length=80)


class ModelTestRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=80)
    api_key: Optional[str] = Field(default=None, max_length=200)


class FavoriteCreate(BaseModel):
    word: str = Field(..., min_length=1, max_length=100)
    meaning: str = Field(default="", max_length=300)
    part_of_speech: str = Field(default="", max_length=80)
    cefr_level: str = Field(default="", max_length=16)
    phonetic: str = Field(default="", max_length=120)
    memory_tip: str = Field(default="", max_length=500)
    example_es: str = Field(default="", max_length=400)
    example_zh: str = Field(default="", max_length=400)
    note: str = Field(default="", max_length=1000)
    source_article_id: Optional[int] = Field(default=None)
    source_title: str = Field(default="", max_length=240)


class FavoriteUpdate(BaseModel):
    note: Optional[str] = Field(default=None, max_length=1000)
    mastery: Optional[int] = Field(default=None, ge=0, le=2)
    review_count: Optional[int] = Field(default=None, ge=0)
    ease: Optional[float] = Field(default=None, ge=1.0, le=5.0)
    interval_days: Optional[int] = Field(default=None, ge=0)
    next_review_at: Optional[int] = Field(default=None, ge=0)


class ReviewRequest(BaseModel):
    rating: int = Field(..., ge=0, le=2)  # 0=生疏, 1=认识, 2=掌握


class TtsPrefetchRequest(BaseModel):
    texts: List[str] = Field(..., max_length=24)
    accent: str = Field(default="es-ES", max_length=10)


# ─────────── Health, Models, Settings, Stats ───────────
@app.get("/api/health")
def health():
    conn = get_db()
    cache_count = conn.execute("SELECT COUNT(*) FROM vocab_cache").fetchone()[0]
    rt = get_runtime_models()
    with LRU_LOCK:
        lru_count = len(LRU_CACHE)
    return {
        "status": "ok",
        "version": "3.0",
        "cached_words": cache_count,
        "lru_cached_words": lru_count,
        "model": rt["model"],
        "fallback_model": rt["fallback_model"],
        "has_server_key": bool(DEFAULT_API_KEY),
        "engine_loaded": _ENGINE_LOADED,
    }


@app.get("/api/models")
async def list_models(refresh: bool = False):
    rt = await asyncio.to_thread(get_runtime_models)
    now = time.time()
    items = MODELS_CACHE["items"]
    if refresh or not items or (now - MODELS_CACHE["ts"]) > MODELS_CACHE_TTL:
        if DEFAULT_API_KEY and HTTP_CLIENT is not None:
            try:
                r = await HTTP_CLIENT.get(
                    f"{DEFAULT_BASE_URL}/models",
                    headers={"Authorization": f"Bearer {DEFAULT_API_KEY}"},
                    timeout=12.0,
                )
                if r.status_code == 200:
                    raw = r.json().get("data", [])
                    items = sorted({str(m.get("id", "")).strip() for m in raw if isinstance(m, dict) and m.get("id")})
                    MODELS_CACHE["ts"] = now
                    MODELS_CACHE["items"] = items
            except Exception as e:
                logger.warning("Fetch upstream models failed: %s", e)
    return {
        "models": items,
        "active_model": rt["model"],
        "fallback_model": rt["fallback_model"],
        "env_default_model": DEFAULT_MODEL,
        "env_fallback_model": FALLBACK_MODEL,
    }


@app.post("/api/settings")
def update_settings(body: SettingsUpdate):
    model = body.model.strip()
    fb = (body.fallback_model or "").strip()
    if not MODEL_ID_RE.match(model):
        raise HTTPException(status_code=400, detail="主模型名称格式不合法")
    if fb and not MODEL_ID_RE.match(fb):
        raise HTTPException(status_code=400, detail="兜底模型名称格式不合法")
    if fb == model:
        fb = ""
    set_runtime_setting("active_model", model)
    set_runtime_setting("fallback_model", fb)
    return {"ok": True, "model": model, "fallback_model": fb}


@app.post("/api/models/test")
async def test_model(body: ModelTestRequest):
    model = body.model.strip()
    if not MODEL_ID_RE.match(model):
        raise HTTPException(status_code=400, detail="模型名称格式不合法")
    api_key = (body.api_key or "").strip() or DEFAULT_API_KEY
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key")
    assert HTTP_CLIENT is not None

    use_td = _should_disable_thinking(model)
    attempts = [True, False] if use_td else [False]
    t0 = time.perf_counter()
    try:
        for attempt_td in attempts:
            t0 = time.perf_counter()
            payload: Dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": '返回纯JSON: {"ok":true}'}],
                "temperature": 0,
                "max_tokens": 32,
                "response_format": {"type": "json_object"},
            }
            if attempt_td:
                payload["thinking"] = {"type": "disabled"}
                payload["chat_template_kwargs"] = {"enable_thinking": False}
            r = await HTTP_CLIENT.post(
                f"{DEFAULT_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=20.0,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000)
            if r.status_code in (400, 422) and attempt_td:
                _remember_thinking_unsupported(model)
                continue
            if r.status_code != 200:
                return {"ok": False, "model": model, "elapsed_ms": elapsed_ms, "detail": f"HTTP {r.status_code}"}
            txt = str(((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            return {
                "ok": True,
                "model": model,
                "elapsed_ms": elapsed_ms,
                "thinking_disabled": attempt_td,
                "sample": txt[:80],
            }
        return {"ok": False, "model": model, "elapsed_ms": round((time.perf_counter() - t0) * 1000), "detail": "参数不受支持"}
    except httpx.TimeoutException:
        return {"ok": False, "model": model, "elapsed_ms": round((time.perf_counter() - t0) * 1000), "detail": "请求超时 (>20s)"}
    except Exception as e:
        return {"ok": False, "model": model, "elapsed_ms": round((time.perf_counter() - t0) * 1000), "detail": str(e)[:120]}


@app.get("/api/stats")
def get_stats():
    now = int(time.time())
    rt = get_runtime_models()
    conn = get_db()
    cached = conn.execute("SELECT COUNT(DISTINCT lemma_key) FROM vocab_cache").fetchone()[0]
    hist = conn.execute("SELECT COUNT(*) FROM history").fetchone()[0]
    fav_total = conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
    fav_mastered = conn.execute("SELECT COUNT(*) FROM favorites WHERE mastery = 2").fetchone()[0]
    fav_due = conn.execute(
        "SELECT COUNT(*) FROM favorites WHERE mastery < 2 AND next_review_at <= ?",
        (now,),
    ).fetchone()[0]
    return {
        "cached_words": cached,
        "history_count": hist,
        "favorites_count": fav_total,
        "mastered_count": fav_mastered,
        "due_count": fav_due,
        "model": rt["model"],
        "fallback_model": rt["fallback_model"],
        "has_server_key": bool(DEFAULT_API_KEY),
    }


@app.get("/api/suggest")
def suggest_words(q: str = Query(default="", max_length=80), limit: int = Query(default=8, ge=1, le=20)):
    needle = normalize_key(q)
    if not needle:
        return []
    ascii_needle = strip_accents_es(needle)
    esc_needle = _escape_like(needle)
    esc_ascii = _escape_like(ascii_needle)
    conn = get_db()
    rows = conn.execute(
        """
        SELECT v.word, v.meaning, v.part_of_speech, v.cefr_level, v.is_verb, v.hit_count,
               CASE WHEN f.word IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
        FROM vocab_cache v
        LEFT JOIN favorites f ON py_lower(f.word) = py_lower(v.word)
        WHERE v.cache_key = v.lemma_key
          AND (v.cache_key LIKE ? ESCAPE '\\' OR v.ascii_key LIKE ? ESCAPE '\\' OR py_lower(v.meaning) LIKE ? ESCAPE '\\')
        ORDER BY
          CASE
            WHEN v.cache_key = ? THEN 0
            WHEN v.cache_key LIKE ? ESCAPE '\\' OR v.ascii_key LIKE ? ESCAPE '\\' THEN 1
            ELSE 2
          END,
          v.hit_count DESC, v.updated_at DESC
        LIMIT ?
        """,
        (
            f"%{esc_needle}%",
            f"%{esc_ascii}%",
            f"%{esc_needle}%",
            needle,
            f"{esc_needle}%",
            f"{esc_ascii}%",
            limit,
        ),
    ).fetchall()
    return [dict(r) for r in rows]


# ─────────── Lookup APIs (Non-stream & Dual-Lane SSE) ───────────
def _sse(event: str, payload: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.post("/api/lookup")
async def lookup_word(req: LookupRequest):
    t0 = time.perf_counter()
    word = req.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail="查询单词不能为空")

    using_server_key = not (req.api_key and req.api_key.strip())
    api_key = (req.api_key or "").strip() or DEFAULT_API_KEY
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key。请在右上角设置中填写，或在服务端配置 AI_API_KEY。")

    if using_server_key and not req.force:
        cached = await asyncio.to_thread(cache_get, word)
        if cached:
            data = cached["data"]
            await asyncio.to_thread(record_history, word, data)
            _schedule_word_tts_warm(data)
            fav = await asyncio.to_thread(is_favorite, data.get("word", word))
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                **data,
                "_meta": {
                    "cached": True,
                    "cache_tier": cached.get("tier", "sqlite"),
                    "elapsed_ms": elapsed_ms,
                    "model": cached["model"],
                    "hit_count": cached["hit_count"],
                    "is_favorite": fav,
                },
            }

    rt = await asyncio.to_thread(get_runtime_models)
    job, is_leader, _q = await _acquire_inflight_job(
        word, api_key, using_server_key, rt["model"], rt["fallback_model"], for_stream=False
    )
    try:
        await job.done_event.wait()
        if job.error is not None or job.result is None:
            raise HTTPException(status_code=job.error_status, detail=job.error or "AI 服务暂时不可用，请稍后重试")
        data = job.result
        fav = False
        if data.get("valid", True) is not False:
            fav = await asyncio.to_thread(is_favorite, data.get("word", word))
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            **data,
            "_meta": {
                "cached": False,
                "deduped": not is_leader,
                "elapsed_ms": elapsed_ms,
                "model": job.used_model,
                "is_favorite": fav,
            },
        }
    finally:
        job.waiters = max(0, job.waiters - 1)


@app.post("/api/lookup/stream")
async def lookup_word_stream(req: LookupRequest, request: Request):
    t0 = time.perf_counter()
    word = req.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail="查询单词不能为空")

    using_server_key = not (req.api_key and req.api_key.strip())
    api_key = (req.api_key or "").strip() or DEFAULT_API_KEY
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key。请在右上角设置中填写，或在服务端配置 AI_API_KEY。")

    async def event_gen() -> AsyncIterator[str]:
        # Tier 1 LRU / Tier 2 SQLite hit
        if using_server_key and not req.force:
            cached = await asyncio.to_thread(cache_get, word)
            if cached:
                data = cached["data"]
                await asyncio.to_thread(record_history, word, data)
                _schedule_word_tts_warm(data)
                fav = await asyncio.to_thread(is_favorite, data.get("word", word))
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                yield _sse(
                    "done",
                    {
                        **data,
                        "_meta": {
                            "cached": True,
                            "cache_tier": cached.get("tier", "sqlite"),
                            "elapsed_ms": elapsed_ms,
                            "model": cached["model"],
                            "hit_count": cached["hit_count"],
                            "is_favorite": fav,
                        },
                    },
                )
                return

        rt = await asyncio.to_thread(get_runtime_models)
        job, is_leader, q = await _acquire_inflight_job(
            word, api_key, using_server_key, rt["model"], rt["fallback_model"], for_stream=True
        )
        assert q is not None
        saw_error = False
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(q.get(), timeout=0.4)
                except asyncio.TimeoutError:
                    if job.done_event.is_set() and q.empty():
                        break
                    continue
                if item is None:
                    break
                ev_name, ev_payload = item
                if ev_name == "error":
                    saw_error = True
                yield _sse(ev_name, ev_payload)

            if saw_error or await request.is_disconnected():
                return

            if job.error is not None or job.result is None:
                yield _sse("error", {"detail": job.error or "AI 服务暂时不可用，请稍后重试"})
                return

            data = job.result
            fav = False
            if data.get("valid", True) is not False:
                fav = await asyncio.to_thread(is_favorite, data.get("word", word))
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            yield _sse(
                "done",
                {
                    **data,
                    "_meta": {
                        "cached": False,
                        "deduped": not is_leader,
                        "elapsed_ms": elapsed_ms,
                        "model": job.used_model,
                        "is_favorite": fav,
                    },
                },
            )
        finally:
            async with INFLIGHT_LOCK:
                if q in job.subscribers:
                    job.subscribers.remove(q)
                if not job.done_event.is_set() and not job.subscribers and job.waiters == 0:
                    job.cancelled = True
                    if INFLIGHT_JOBS.get(job.key) is job:
                        INFLIGHT_JOBS.pop(job.key, None)
                    if job.task is not None and not job.task.done():
                        job.task.cancel()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ─────────── History APIs ───────────
@app.get("/api/history")
def list_history(q: str = Query(default="", max_length=80), limit: int = Query(default=60, ge=1, le=200)):
    needle = normalize_key(q)
    conn = get_db()
    if needle:
        esc_raw = _escape_like(needle)
        esc_norm = _escape_like(strip_accents_es(needle))
        rows = conn.execute(
            """
            SELECT h.word, h.query_word, h.meaning, h.part_of_speech, h.cefr_level,
                   h.is_verb, h.lookup_count, h.last_looked_at,
                   CASE WHEN f.word IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM history h
            LEFT JOIN favorites f ON py_lower(f.word) = py_lower(h.word)
            WHERE es_norm(h.word) LIKE ? ESCAPE '\\'
               OR py_lower(h.meaning) LIKE ? ESCAPE '\\'
               OR es_norm(h.query_word) LIKE ? ESCAPE '\\'
            ORDER BY h.last_looked_at DESC
            LIMIT ?
            """,
            (f"%{esc_norm}%", f"%{esc_raw}%", f"%{esc_norm}%", limit),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT h.word, h.query_word, h.meaning, h.part_of_speech, h.cefr_level,
                   h.is_verb, h.lookup_count, h.last_looked_at,
                   CASE WHEN f.word IS NOT NULL THEN 1 ELSE 0 END AS is_favorite
            FROM history h
            LEFT JOIN favorites f ON py_lower(f.word) = py_lower(h.word)
            ORDER BY h.last_looked_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/history/{word}")
def delete_history_item(word: str):
    conn = get_db()
    conn.execute("DELETE FROM history WHERE py_lower(word) = ?", (normalize_key(word),))
    conn.commit()
    return {"ok": True}


@app.delete("/api/history")
def clear_history():
    conn = get_db()
    conn.execute("DELETE FROM history")
    conn.commit()
    return {"ok": True}


# ─────────── Favorites & SRS Flashcard APIs ───────────
@app.get("/api/favorites")
def list_favorites(
    status: str = Query(default="all", max_length=16),
    q: str = Query(default="", max_length=80),
):
    now = int(time.time())
    where: List[str] = []
    params: List[Any] = []
    if status in ("0", "1", "2"):
        where.append("mastery = ?")
        params.append(int(status))
    elif status == "due":
        where.append("mastery < 2 AND next_review_at <= ?")
        params.append(now)

    needle = normalize_key(q)
    if needle:
        esc_raw = _escape_like(needle)
        esc_norm = _escape_like(strip_accents_es(needle))
        where.append("(es_norm(word) LIKE ? ESCAPE '\\' OR py_lower(meaning) LIKE ? ESCAPE '\\' OR py_lower(note) LIKE ? ESCAPE '\\')")
        params.extend([f"%{esc_norm}%", f"%{esc_raw}%", f"%{esc_raw}%"])

    sql = "SELECT * FROM favorites"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY next_review_at ASC, updated_at DESC LIMIT 500"

    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/favorites")
def add_favorite(item: FavoriteCreate):
    word = item.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail="单词不能为空")
    now = int(time.time())
    conn = get_db()

    meaning = item.meaning.strip()
    pos = item.part_of_speech.strip()
    cefr = item.cefr_level.strip()
    phonetic = item.phonetic.strip()
    tip = item.memory_tip.strip()
    ex_es = item.example_es.strip()
    ex_zh = item.example_zh.strip()
    if not meaning:
        row = conn.execute(
            "SELECT data_json FROM vocab_cache WHERE cache_key = ? OR lemma_key = ? LIMIT 1",
            (normalize_key(word), normalize_key(word)),
        ).fetchone()
        if row:
            summary = _extract_summary(json.loads(row["data_json"]))
            meaning = meaning or summary["meaning"]
            pos = pos or summary["part_of_speech"]
            cefr = cefr or summary["cefr_level"]
            phonetic = phonetic or summary["phonetic"]
            tip = tip or summary["memory_tip"]
            ex_es = ex_es or summary["example_es"]
            ex_zh = ex_zh or summary["example_zh"]

    conn.execute(
        """
        INSERT INTO favorites (
            word, meaning, part_of_speech, cefr_level, phonetic, memory_tip,
            example_es, example_zh, note, source_article_id, source_title, mastery, review_count, ease,
            interval_days, next_review_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 2.5, 0, ?, ?, ?)
        ON CONFLICT(word) DO UPDATE SET
            meaning=COALESCE(NULLIF(excluded.meaning, ''), favorites.meaning),
            part_of_speech=COALESCE(NULLIF(excluded.part_of_speech, ''), favorites.part_of_speech),
            cefr_level=COALESCE(NULLIF(excluded.cefr_level, ''), favorites.cefr_level),
            phonetic=COALESCE(NULLIF(excluded.phonetic, ''), favorites.phonetic),
            memory_tip=COALESCE(NULLIF(excluded.memory_tip, ''), favorites.memory_tip),
            example_es=COALESCE(NULLIF(excluded.example_es, ''), favorites.example_es),
            example_zh=COALESCE(NULLIF(excluded.example_zh, ''), favorites.example_zh),
            note=CASE WHEN excluded.note != '' THEN excluded.note ELSE favorites.note END,
            source_article_id=COALESCE(excluded.source_article_id, favorites.source_article_id),
            source_title=COALESCE(NULLIF(excluded.source_title, ''), favorites.source_title),
            updated_at=excluded.updated_at
        """,
        (word, meaning, pos, cefr, phonetic, tip, ex_es, ex_zh, item.note.strip(), item.source_article_id, item.source_title.strip(), now, now, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM favorites WHERE word = ?", (word,)).fetchone()
    return dict(row)


@app.patch("/api/favorites/{word}")
def update_favorite(word: str, body: FavoriteUpdate):
    now = int(time.time())
    conn = get_db()
    row = conn.execute("SELECT * FROM favorites WHERE py_lower(word) = ?", (normalize_key(word),)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="生词不存在")

    note = body.note.strip() if body.note is not None else row["note"]
    mastery = body.mastery if body.mastery is not None else row["mastery"]
    review_count = body.review_count if body.review_count is not None else row["review_count"]
    ease = float(body.ease) if body.ease is not None else float(row["ease"])
    interval_days = body.interval_days if body.interval_days is not None else int(row["interval_days"])

    if body.next_review_at is not None:
        next_review = body.next_review_at
    else:
        next_review = int(row["next_review_at"])
        if body.mastery is not None:
            if body.mastery == 2:
                next_review = now + 30 * 86400
            elif body.mastery == 1:
                if int(row["mastery"]) != 1 or next_review <= now:
                    next_review = now + 86400
            elif body.mastery == 0:
                next_review = now

    conn.execute(
        """
        UPDATE favorites
        SET note = ?, mastery = ?, review_count = ?, ease = ?, interval_days = ?, next_review_at = ?, updated_at = ?
        WHERE word = ?
        """,
        (note, mastery, review_count, ease, interval_days, next_review, now, row["word"]),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM favorites WHERE word = ?", (row["word"],)).fetchone()
    return dict(updated)


@app.post("/api/favorites/{word}/review")
def review_favorite(word: str, body: ReviewRequest):
    now = int(time.time())
    conn = get_db()
    row = conn.execute("SELECT * FROM favorites WHERE py_lower(word) = ?", (normalize_key(word),)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="生词不存在")

    prev_srs = {
        "mastery": int(row["mastery"]),
        "review_count": int(row["review_count"] or 0),
        "ease": float(row["ease"] or 2.5),
        "interval_days": int(row["interval_days"] or 0),
        "next_review_at": int(row["next_review_at"] or 0),
    }

    ease = prev_srs["ease"]
    interval = prev_srs["interval_days"]
    reviews = prev_srs["review_count"] + 1

    if body.rating == 0:  # 生疏：重新学
        mastery = 0
        interval = 0
        ease = max(1.3, ease - 0.2)
        next_review = now + 10 * 60
    elif body.rating == 1:  # 认识：延长间隔
        mastery = 1
        interval = 1 if interval == 0 else max(2, round(interval * ease * 0.8))
        next_review = now + interval * 86400
    else:  # 掌握：长间隔
        mastery = 2
        ease = min(3.0, ease + 0.1)
        interval = 7 if interval < 3 else max(14, round(interval * ease))
        next_review = now + interval * 86400

    conn.execute(
        """
        UPDATE favorites
        SET mastery = ?, review_count = ?, ease = ?, interval_days = ?, next_review_at = ?, updated_at = ?
        WHERE word = ?
        """,
        (mastery, reviews, ease, interval, next_review, now, row["word"]),
    )
    conn.commit()
    updated = conn.execute("SELECT * FROM favorites WHERE word = ?", (row["word"],)).fetchone()
    res = dict(updated)
    res["_previous"] = prev_srs
    return res


@app.delete("/api/favorites/{word}")
def delete_favorite(word: str):
    conn = get_db()
    conn.execute("DELETE FROM favorites WHERE py_lower(word) = ?", (normalize_key(word),))
    conn.commit()
    return {"ok": True}


def _csv_safe(val: Any) -> str:
    s = str(val or "")
    stripped = s.lstrip(" \t\r\n")
    if s and (s[0] in ("=", "+", "-", "@", "\t", "\r") or (stripped and stripped[0] in ("=", "+", "-", "@"))):
        return "'" + s
    return s


@app.get("/api/export/csv")
def export_favorites_csv():
    conn = get_db()
    rows = conn.execute(
        "SELECT word, phonetic, part_of_speech, cefr_level, meaning, memory_tip, example_es, example_zh, note, mastery "
        "FROM favorites ORDER BY created_at DESC"
    ).fetchall()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["Word", "Phonetic", "POS", "CEFR", "Meaning", "MemoryTip", "Example_ES", "Example_ZH", "Note", "Mastery"])
    status_map = {0: "生词", 1: "复习中", 2: "已掌握"}
    for r in rows:
        writer.writerow(
            [
                _csv_safe(r["word"]),
                _csv_safe(r["phonetic"]),
                _csv_safe(r["part_of_speech"]),
                _csv_safe(r["cefr_level"]),
                _csv_safe(r["meaning"]),
                _csv_safe(r["memory_tip"]),
                _csv_safe(r["example_es"]),
                _csv_safe(r["example_zh"]),
                _csv_safe(r["note"]),
                status_map.get(r["mastery"], "生词"),
            ]
        )

    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="palabrahub-vocab.csv"'},
    )


# ─────────── Server-side Neural Spanish TTS (priority lanes + FileResponse) ───────────
@app.post("/api/tts/prefetch")
async def tts_prefetch(body: TtsPrefetchRequest):
    seen = set()
    queued = 0
    accent = body.accent if body.accent in TTS_VOICES else "es-ES"
    for raw in body.texts[:24]:
        t = re.sub(r"\s+", " ", str(raw or "")).strip()
        if t and t != "-" and len(t) <= 240 and t.lower() not in seen:
            seen.add(t.lower())
            if _enqueue_tts_bg(t, accent):
                queued += 1
    return {"queued": queued}


@app.get("/api/tts")
async def tts_audio(
    text: str = Query(..., min_length=1, max_length=240),
    accent: str = Query(default="es-ES", max_length=10),
):
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        raise HTTPException(status_code=400, detail="朗读文本不能为空")
    mp3_path = await _ensure_tts_file(clean, accent, background=False)
    if mp3_path is None:
        raise HTTPException(status_code=502, detail="语音合成暂不可用")
    return FileResponse(
        path=str(mp3_path),
        media_type="audio/mpeg",
        headers={"Cache-Control": "public, max-age=2592000, immutable"},
    )


import reader_routes
reader_routes.configure_reader_routes(
    get_db=get_db,
    get_runtime_models=get_runtime_models,
    default_api_key=DEFAULT_API_KEY,
    default_base_url=DEFAULT_BASE_URL,
    get_http_client=lambda: HTTP_CLIENT,
    cache_get=cache_get,
    acquire_inflight_job=_acquire_inflight_job,
    inflight_lock=INFLIGHT_LOCK,
    inflight_jobs=INFLIGHT_JOBS,
    parse_ai_json=_parse_ai_json,
    should_disable_thinking=_should_disable_thinking,
    remember_thinking_unsupported=_remember_thinking_unsupported,
    normalize_key=normalize_key,
    is_favorite=is_favorite,
    record_history=record_history,
    spanish_engine=_spanish_engine_mod,
    sse_fn=_sse,
)
app.include_router(reader_routes.router)

static_dir = BASE_DIR / "static"
if static_dir.exists():
    app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", 5200))
    uvicorn.run("main:app", host="127.0.0.1", port=port, reload=False, log_level="info")
