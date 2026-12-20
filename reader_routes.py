"""FastAPI routes for PalabraHub Reader (M1 core loop + silent pre-translation + contextual lookup)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

import reader_store as store
import rss_fetcher as fetcher

logger = logging.getLogger("palabrahub.reader.routes")

router = APIRouter(prefix="/api", tags=["reader"])

# Dependency bundle injected by main.py
_deps: Dict[str, Any] = {}

# Translation inflight deduplication: (article_id, para_idx) -> asyncio.Future[str]
_PARA_INFLIGHT: Dict[Tuple[int, int], asyncio.Future] = {}
_TITLE_INFLIGHT: Dict[int, asyncio.Future] = {}
_TRANSLATE_SEM = asyncio.Semaphore(3)

# Active silent pre-translation state (one active article at a time to avoid wasting tokens)
_ACTIVE_PRETRANS_ARTICLE_ID: Optional[int] = None
_ACTIVE_PRETRANS_TASK: Optional[asyncio.Task] = None
_PRETRANS_STATUS: Dict[int, Dict[str, Any]] = {}

TRANSLATE_SYSTEM_PROMPT = (
    "你是专业西班牙语新闻与文学翻译引擎。将输入的西班牙语段落翻译为自然、准确、简洁的简体中文。\n"
    "规则：\n"
    "1. 严格忠实原文事实、人名、地名、机构名、数字与引号；冷僻专名可括号附原文。\n"
    "2. 不要添加解释、注释、标题前缀、Markdown 或引号包裹。\n"
    "3. 参考提供的文章标题与上文语境准确处理代词与多义词。\n"
    "4. 只输出翻译后的纯中文文本。"
)

CONTEXT_MEANING_PROMPT = (
    "你是西班牙语语境释义助手。给定目标词（及其原形）和它所在的完整句子，"
    "只输出紧凑单行JSON（无Markdown）：\n"
    '{"context_meaning":"该词在本句中的精确中文义项(≤18字)","pos_in_context":"本句词性简写","grammar_hint":"本句语法作用极简说明或null"}'
)


def configure_reader_routes(
    *,
    get_db: Callable,
    get_runtime_models: Callable,
    default_api_key: str,
    default_base_url: str,
    get_http_client: Callable[[], Optional[httpx.AsyncClient]],
    cache_get: Callable,
    acquire_inflight_job: Callable,
    inflight_lock: asyncio.Lock,
    inflight_jobs: Dict[str, Any],
    parse_ai_json: Callable,
    should_disable_thinking: Callable,
    remember_thinking_unsupported: Callable,
    normalize_key: Callable,
    is_favorite: Callable,
    record_history: Callable,
    spanish_engine: Any,
    sse_fn: Callable[[str, Dict[str, Any]], str],
) -> None:
    _deps.update(
        {
            "get_db": get_db,
            "get_runtime_models": get_runtime_models,
            "default_api_key": default_api_key,
            "default_base_url": default_base_url,
            "get_http_client": get_http_client,
            "cache_get": cache_get,
            "acquire_inflight_job": acquire_inflight_job,
            "inflight_lock": inflight_lock,
            "inflight_jobs": inflight_jobs,
            "parse_ai_json": parse_ai_json,
            "should_disable_thinking": should_disable_thinking,
            "remember_thinking_unsupported": remember_thinking_unsupported,
            "normalize_key": normalize_key,
            "is_favorite": is_favorite,
            "record_history": record_history,
            "spanish_engine": spanish_engine,
            "sse": sse_fn,
        }
    )
    store.configure_store(get_db, normalize_key)


def _api_key(override: Optional[str] = None) -> str:
    k = (override or "").strip() or _deps.get("default_api_key", "")
    return k


def _sse(event: str, payload: Dict[str, Any]) -> str:
    return _deps["sse"](event, payload)


async def _call_chat_completion(
    system_prompt: str,
    user_prompt: str,
    *,
    api_key: str,
    max_tokens: int = 500,
    temperature: float = 0.15,
    json_mode: bool = False,
) -> Tuple[str, str]:
    """Single lightweight chat completion call with model fallback & thinking-disable."""
    client: Optional[httpx.AsyncClient] = _deps["get_http_client"]()
    if client is None:
        raise RuntimeError("HTTP 客户端未就绪")
    rt = await asyncio.to_thread(_deps["get_runtime_models"])
    models = [rt["model"]]
    if rt.get("fallback_model") and rt["fallback_model"] != rt["model"]:
        models.append(rt["fallback_model"])
    base_url = _deps["default_base_url"].rstrip("/")
    url = f"{base_url}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    last_err: Optional[Exception] = None
    for model in models:
        disable_thinking = _deps["should_disable_thinking"](model)
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if disable_thinking:
            payload["thinking"] = {"type": "disabled"}
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        try:
            resp = await client.post(url, headers=headers, json=payload, timeout=30.0)
            if resp.status_code == 400 and disable_thinking:
                body_low = resp.text.lower()
                if any(w in body_low for w in ("thinking", "chat_template", "enable_thinking", "unknown")):
                    _deps["remember_thinking_unsupported"](model)
                    payload.pop("thinking", None)
                    payload.pop("chat_template_kwargs", None)
                    resp = await client.post(url, headers=headers, json=payload, timeout=30.0)
            resp.raise_for_status()
            data = resp.json()
            text = (data["choices"][0]["message"]["content"] or "").strip()
            if not text:
                raise RuntimeError("模型返回空内容")
            return text, model
        except Exception as e:
            last_err = e
            logger.warning("Reader LLM call failed on model=%s: %s", model, e)
            continue
    raise RuntimeError(f"翻译模型调用失败: {last_err}")


async def _translate_paragraph_core(article_id: int, para_idx: int, api_key: str) -> Dict[str, Any]:
    para = await asyncio.to_thread(store.get_paragraph, article_id, para_idx)
    if not para:
        raise HTTPException(status_code=404, detail="段落不存在")
    if para.get("translation_zh"):
        return {
            "article_id": article_id,
            "para_idx": para_idx,
            "translation_zh": para["translation_zh"],
            "model": para.get("translation_model", ""),
            "cached": True,
        }
    text_es = (para.get("content_es") or "").strip()
    if not text_es:
        return {"article_id": article_id, "para_idx": para_idx, "translation_zh": "", "model": "", "cached": True}

    key = (article_id, para_idx)
    fut = _PARA_INFLIGHT.get(key)
    if fut is not None:
        zh, model = await asyncio.shield(fut)
        return {"article_id": article_id, "para_idx": para_idx, "translation_zh": zh, "model": model, "cached": False, "deduped": True}

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _PARA_INFLIGHT[key] = fut
    try:
        prev_ctx = await asyncio.to_thread(store.get_prev_paragraph_text, article_id, para_idx)
        parts = []
        if para.get("article_title"):
            parts.append(f"文章标题：{para['article_title']}")
        if prev_ctx:
            parts.append(f"上文末尾（仅作语境参考，勿翻译）：{prev_ctx}")
        parts.append(f"请翻译以下段落：\n{text_es}")
        user_prompt = "\n\n".join(parts)

        async with _TRANSLATE_SEM:
            zh, model = await _call_chat_completion(
                TRANSLATE_SYSTEM_PROMPT,
                user_prompt,
                api_key=api_key,
                max_tokens=min(900, max(200, len(text_es) * 2)),
                temperature=0.15,
                json_mode=False,
            )
        # Clean stray quotes/markdown fences
        zh = zh.strip().strip("`").strip()
        if zh.startswith("```"):
            zh = zh.replace("```", "").strip()
        await asyncio.to_thread(store.save_paragraph_translation, article_id, para_idx, zh, model)
        if not fut.done():
            fut.set_result((zh, model))
        return {"article_id": article_id, "para_idx": para_idx, "translation_zh": zh, "model": model, "cached": False}
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _PARA_INFLIGHT.pop(key, None)


async def _translate_title_core(article_id: int, api_key: str) -> Dict[str, Any]:
    art = await asyncio.to_thread(store.get_article_detail, article_id)
    if not art:
        raise HTTPException(status_code=404, detail="文章不存在")
    if art.get("title_zh"):
        return {"article_id": article_id, "title_zh": art["title_zh"], "cached": True}

    fut = _TITLE_INFLIGHT.get(article_id)
    if fut is not None:
        zh = await asyncio.shield(fut)
        return {"article_id": article_id, "title_zh": zh, "cached": False, "deduped": True}

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _TITLE_INFLIGHT[article_id] = fut
    try:
        async with _TRANSLATE_SEM:
            zh, _model = await _call_chat_completion(
                TRANSLATE_SYSTEM_PROMPT,
                f"请翻译以下新闻标题：\n{art['title']}",
                api_key=api_key,
                max_tokens=160,
                temperature=0.15,
                json_mode=False,
            )
        zh = zh.strip().strip("`").strip()
        await asyncio.to_thread(store.save_title_translation, article_id, zh)
        if not fut.done():
            fut.set_result(zh)
        return {"article_id": article_id, "title_zh": zh, "cached": False}
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _TITLE_INFLIGHT.pop(article_id, None)


# ─────────── Silent Background Pre-Translation ───────────
def _stop_pretranslation() -> None:
    global _ACTIVE_PRETRANS_ARTICLE_ID, _ACTIVE_PRETRANS_TASK
    if _ACTIVE_PRETRANS_ARTICLE_ID is not None:
        st = _PRETRANS_STATUS.get(_ACTIVE_PRETRANS_ARTICLE_ID)
        if st:
            st["running"] = False
    if _ACTIVE_PRETRANS_TASK is not None and not _ACTIVE_PRETRANS_TASK.done():
        _ACTIVE_PRETRANS_TASK.cancel()
    _ACTIVE_PRETRANS_ARTICLE_ID = None
    _ACTIVE_PRETRANS_TASK = None


async def _run_pretranslation(article_id: int, api_key: str) -> None:
    global _ACTIVE_PRETRANS_ARTICLE_ID
    try:
        counts = await asyncio.to_thread(store.get_translation_counts, article_id)
        _PRETRANS_STATUS[article_id] = {
            "article_id": article_id,
            "running": True,
            "translated": counts["translated"],
            "total": counts["total"],
            "failed": 0,
        }
        # 1) Translate title silently if missing
        try:
            await _translate_title_core(article_id, api_key)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Pre-translate title failed art=%d: %s", article_id, e)

        # 2) Sequentially translate missing paragraphs (2 at a time for gentle speed)
        pending = await asyncio.to_thread(store.get_untranslated_para_indices, article_id)
        batch_size = 2
        for i in range(0, len(pending), batch_size):
            if _ACTIVE_PRETRANS_ARTICLE_ID != article_id:
                break
            chunk = pending[i : i + batch_size]
            results = await asyncio.gather(
                *[_translate_paragraph_core(article_id, idx, api_key) for idx in chunk],
                return_exceptions=True,
            )
            st = _PRETRANS_STATUS.get(article_id)
            if st is None:
                break
            for r in results:
                if isinstance(r, asyncio.CancelledError):
                    raise r
                if isinstance(r, Exception):
                    st["failed"] += 1
                    logger.warning("Pre-translate para failed art=%d: %s", article_id, r)
            counts = await asyncio.to_thread(store.get_translation_counts, article_id)
            st["translated"] = counts["translated"]
            st["total"] = counts["total"]
            # Tiny yield so interactive user clicks get immediate scheduling priority
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        logger.info("Pre-translation cancelled for article %d", article_id)
    finally:
        st = _PRETRANS_STATUS.get(article_id)
        if st:
            st["running"] = False
        if _ACTIVE_PRETRANS_ARTICLE_ID == article_id:
            _ACTIVE_PRETRANS_ARTICLE_ID = None


def _start_pretranslation(article_id: int, api_key: str) -> None:
    global _ACTIVE_PRETRANS_ARTICLE_ID, _ACTIVE_PRETRANS_TASK
    if not api_key:
        return
    if _ACTIVE_PRETRANS_ARTICLE_ID == article_id and _ACTIVE_PRETRANS_TASK and not _ACTIVE_PRETRANS_TASK.done():
        return
    _stop_pretranslation()
    _ACTIVE_PRETRANS_ARTICLE_ID = article_id
    counts = store.get_translation_counts(article_id)
    _PRETRANS_STATUS[article_id] = {
        "article_id": article_id,
        "running": True,
        "translated": counts["translated"],
        "total": counts["total"],
        "failed": 0,
    }
    _ACTIVE_PRETRANS_TASK = asyncio.create_task(_run_pretranslation(article_id, api_key))


# ─────────── Request Schemas ───────────
class SourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    url: str = Field(..., min_length=8, max_length=500)
    site_type: str = Field(default="auto", max_length=32)
    category: str = Field(default="综合", max_length=32)
    enabled: bool = True


class SourceUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    category: Optional[str] = Field(default=None, max_length=32)
    enabled: Optional[bool] = None
    site_type: Optional[str] = Field(default=None, max_length=32)


class ArticleImportRequest(BaseModel):
    mode: str = Field(default="url")  # "url" | "text"
    url: Optional[str] = Field(default=None, max_length=1000)
    title: Optional[str] = Field(default=None, max_length=240)
    text: Optional[str] = Field(default=None, max_length=120000)


class ArticlePatchRequest(BaseModel):
    read_progress_para: Optional[int] = Field(default=None, ge=0)
    is_read: Optional[bool] = None
    is_archived: Optional[bool] = None


class WordLookupInArticleRequest(BaseModel):
    word: str = Field(..., min_length=1, max_length=100)
    para_idx: int = Field(default=0, ge=0)
    context_sentence: str = Field(default="", max_length=600)
    api_key: Optional[str] = Field(default=None, max_length=200)
    force: bool = False


class TranslateKeyBody(BaseModel):
    api_key: Optional[str] = Field(default=None, max_length=200)


# ─────────── RSS Source Endpoints ───────────
@router.get("/rss/sources")
def api_list_sources():
    return {"sources": store.list_sources()}


@router.post("/rss/sources")
async def api_create_source(body: SourceCreate):
    try:
        valid_url = await fetcher.validate_public_url(body.url)
        raw, _final, ctype = await fetcher.fetch_url_bytes(valid_url, max_bytes=fetcher.MAX_RSS_BYTES, is_rss=True)
        parsed = await asyncio.to_thread(fetcher.parse_feed_xml, raw, ctype)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"RSS 源校验失败：{e}")

    site_type = body.site_type
    if site_type == "auto" and "bbci.co.uk/mundo" in valid_url.lower():
        site_type = "bbc_mundo"
    try:
        src = await asyncio.to_thread(
            store.create_source,
            body.name or parsed.get("title") or "自定义源",
            valid_url,
            site_type,
            body.category,
            1 if body.enabled else 0,
        )
    except Exception as e:
        if "UNIQUE" in str(e).upper():
            raise HTTPException(status_code=409, detail="该 RSS 订阅源已存在")
        raise HTTPException(status_code=500, detail=str(e))
    return {"source": src, "preview_count": len(parsed["items"]), "feed_title": parsed.get("title", "")}


@router.patch("/rss/sources/{source_id}")
def api_update_source(source_id: int, body: SourceUpdate):
    src = store.update_source(source_id, body.model_dump(exclude_none=True))
    if not src:
        raise HTTPException(status_code=404, detail="订阅源不存在")
    return {"source": src}


@router.delete("/rss/sources/{source_id}")
def api_delete_source(source_id: int):
    if not store.delete_source(source_id):
        raise HTTPException(status_code=404, detail="订阅源不存在")
    return {"ok": True}


async def _fetch_source_articles(src: Dict[str, Any], limit_new: int = 8) -> Dict[str, Any]:
    sid = int(src["id"])
    added = 0
    skipped = 0
    failed = 0
    try:
        raw, _final, ctype = await fetcher.fetch_url_bytes(src["url"], max_bytes=fetcher.MAX_RSS_BYTES, is_rss=True)
        parsed = await asyncio.to_thread(fetcher.parse_feed_xml, raw, ctype)
        items = parsed["items"][:20]
        fetched_full = 0

        for it in items:
            link = it["link"]
            existing = await asyncio.to_thread(store.get_article_row_by_url, link)
            if existing and existing.get("fetch_mode") == "full":
                skipped += 1
                continue
            if fetched_full >= limit_new and not existing:
                # Save metadata as summary_only? Better: just keep feed focused on top fresh full articles
                continue

            try:
                art = await fetcher.fetch_and_extract_article(
                    link,
                    site_type=src.get("site_type", "auto"),
                    fallback_title=it.get("title", ""),
                    fallback_summary=it.get("summary", ""),
                    rss_content_html=it.get("content_html", ""),
                )
                _, created = await asyncio.to_thread(
                    store.upsert_article_with_paragraphs,
                    url=link,
                    title=art["title"],
                    paragraphs=art["paragraphs"],
                    source_id=sid,
                    guid=it.get("guid", ""),
                    summary=art.get("summary", ""),
                    author=art.get("author") or it.get("author", ""),
                    published_at=it.get("published_at", 0),
                    cover_image_url=art.get("cover_image_url") or it.get("cover_image_url", ""),
                    fetch_mode=art.get("fetch_mode", "full"),
                    replace_paragraphs_if_better=True,
                )
                if created:
                    added += 1
                fetched_full += 1
            except Exception as e:
                failed += 1
                fetched_full += 1  # Count toward per-refresh cap even when falling back
                logger.warning("Failed extracting %s from %s: %s", link, src["name"], e)
                # Store summary fallback so user still sees the item and can retry
                if not existing and it.get("summary"):
                    await asyncio.to_thread(
                        store.upsert_article_with_paragraphs,
                        url=link,
                        title=it["title"],
                        paragraphs=[{"block_type": "p", "content_es": it["summary"]}],
                        source_id=sid,
                        guid=it.get("guid", ""),
                        summary=it["summary"],
                        author=it.get("author", ""),
                        published_at=it.get("published_at", 0),
                        cover_image_url=it.get("cover_image_url", ""),
                        fetch_mode="summary_only",
                    )
                    added += 1

        await asyncio.to_thread(store.mark_source_fetch, sid, "ok", "")
        return {"source_id": sid, "name": src["name"], "status": "ok", "added": added, "skipped": skipped, "failed": failed}
    except Exception as e:
        await asyncio.to_thread(store.mark_source_fetch, sid, "error", str(e))
        return {"source_id": sid, "name": src["name"], "status": "error", "error": str(e), "added": added, "failed": failed}


@router.post("/rss/sources/{source_id}/fetch")
async def api_fetch_one_source(source_id: int, limit: int = Query(default=6, ge=1, le=15)):
    src = await asyncio.to_thread(store.get_source, source_id)
    if not src:
        raise HTTPException(status_code=404, detail="订阅源不存在")
    res = await _fetch_source_articles(src, limit_new=limit)
    return res


@router.post("/rss/refresh")
async def api_refresh_all_sources(limit_per_source: int = Query(default=5, ge=1, le=10)):
    sources = await asyncio.to_thread(store.list_sources)
    enabled = [s for s in sources if s.get("enabled")]
    if not enabled:
        return {"results": [], "total_added": 0}
    results = []
    for s in enabled:
        results.append(await _fetch_source_articles(s, limit_new=limit_per_source))
    return {"results": results, "total_added": sum(r.get("added", 0) for r in results)}


# ─────────── Article Endpoints ───────────
@router.get("/articles")
def api_list_articles(
    source_id: Optional[int] = Query(default=None),
    status: str = Query(default="all"),
    q: str = Query(default="", max_length=80),
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    return store.list_articles(source_id=source_id, status=status, q=q, limit=limit, offset=offset)


@router.post("/articles/import")
async def api_import_article(body: ArticleImportRequest):
    mode = (body.mode or "url").lower()
    if mode == "text":
        if not body.text or not body.text.strip():
            raise HTTPException(status_code=400, detail="请粘贴西语文章正文")
        art = await asyncio.to_thread(fetcher.build_manual_article, body.title or "手动导入文章", body.text)
        fake_url = f"manual://{int(time.time() * 1000)}"
        art_id, _ = await asyncio.to_thread(
            store.upsert_article_with_paragraphs,
            url=fake_url,
            title=art["title"],
            paragraphs=art["paragraphs"],
            source_id=None,
            summary=art["summary"],
            fetch_mode="manual",
        )
        return {"article_id": art_id, "fetch_mode": "manual", "title": art["title"], "para_count": len(art["paragraphs"])}

    if not body.url or not body.url.strip():
        raise HTTPException(status_code=400, detail="请输入文章 URL")
    try:
        valid_url = await fetcher.validate_public_url(body.url)
        art = await fetcher.fetch_and_extract_article(valid_url, fallback_title=(body.title or "").strip())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"抓取文章失败：{e}")

    art_id, created = await asyncio.to_thread(
        store.upsert_article_with_paragraphs,
        url=valid_url,
        title=art["title"],
        paragraphs=art["paragraphs"],
        source_id=None,
        summary=art.get("summary", ""),
        author=art.get("author", ""),
        cover_image_url=art.get("cover_image_url", ""),
        fetch_mode=art.get("fetch_mode", "full"),
        replace_paragraphs_if_better=True,
    )
    return {
        "article_id": art_id,
        "created": created,
        "fetch_mode": art.get("fetch_mode", "full"),
        "title": art["title"],
        "para_count": len(art["paragraphs"]),
    }


@router.get("/articles/{article_id}")
async def api_get_article(
    article_id: int,
    prefetch: int = Query(default=1, ge=0, le=1),
):
    detail = await asyncio.to_thread(store.get_article_detail, article_id)
    if not detail:
        raise HTTPException(status_code=404, detail="文章不存在")

    # Trigger silent background pre-translation on open (does NOT display automatically)
    api_key = _api_key()
    if prefetch == 1 and api_key and detail["translated_count"] < detail["translatable_count"]:
        _start_pretranslation(article_id, api_key)
    detail["pretranslate"] = _PRETRANS_STATUS.get(
        article_id,
        {
            "article_id": article_id,
            "running": False,
            "translated": detail["translated_count"],
            "total": detail["translatable_count"],
            "failed": 0,
        },
    )
    return detail


@router.get("/articles/{article_id}/cover")
async def api_get_article_cover(article_id: int):
    detail = await asyncio.to_thread(store.get_article_detail, article_id)
    if not detail or not detail.get("cover_image_url"):
        raise HTTPException(status_code=404, detail="无封面图")
    data_dir = Path(os.getenv("DATA_DIR", "/opt/spanish-vocab/data"))
    cover_dir = data_dir / "covers"
    try:
        img_path, mime = await fetcher.ensure_cover_cached(detail["cover_image_url"], cover_dir)
    except Exception as e:
        logger.warning("Cover proxy failed for art=%d: %s", article_id, e)
        raise HTTPException(status_code=502, detail="封面图加载失败")
    return FileResponse(
        path=str(img_path),
        media_type=mime,
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


@router.get("/articles/{article_id}/translations")
async def api_get_article_translations(article_id: int):
    """Lightweight poll endpoint returning all translated paragraphs & title for instant client sync."""
    detail = await asyncio.to_thread(store.get_article_detail, article_id)
    if not detail:
        raise HTTPException(status_code=404, detail="文章不存在")
    tmap = {
        str(p["para_idx"]): p["translation_zh"]
        for p in detail.get("paragraphs", [])
        if p.get("translation_zh")
    }
    st = _PRETRANS_STATUS.get(article_id) or {}
    return {
        "article_id": article_id,
        "title_zh": detail.get("title_zh", ""),
        "translations": tmap,
        "translated": detail["translated_count"],
        "total": detail["translatable_count"],
        "running": bool(st.get("running", False) and _ACTIVE_PRETRANS_ARTICLE_ID == article_id),
    }


@router.get("/articles/{article_id}/pretranslate/status")
async def api_pretranslate_status(article_id: int):
    counts = await asyncio.to_thread(store.get_translation_counts, article_id)
    st = _PRETRANS_STATUS.get(article_id) or {}
    return {
        "article_id": article_id,
        "running": bool(st.get("running", False) and _ACTIVE_PRETRANS_ARTICLE_ID == article_id),
        "translated": counts["translated"],
        "total": counts["total"],
        "failed": int(st.get("failed", 0)),
    }


@router.post("/articles/{article_id}/pretranslate/stop")
def api_pretranslate_stop(article_id: int):
    if _ACTIVE_PRETRANS_ARTICLE_ID == article_id:
        _stop_pretranslation()
    return {"ok": True}


@router.patch("/articles/{article_id}")
def api_patch_article(article_id: int, body: ArticlePatchRequest):
    updated = store.update_article_meta(article_id, body.model_dump(exclude_none=True))
    if not updated:
        raise HTTPException(status_code=404, detail="文章不存在")
    return updated


@router.delete("/articles/{article_id}")
def api_delete_article(article_id: int):
    if _ACTIVE_PRETRANS_ARTICLE_ID == article_id:
        _stop_pretranslation()
    if not store.delete_article(article_id):
        raise HTTPException(status_code=404, detail="文章不存在")
    return {"ok": True}


# ─────────── Translation Endpoints ───────────
@router.post("/articles/{article_id}/translate-title")
async def api_translate_title(article_id: int, body: Optional[TranslateKeyBody] = None):
    api_key = _api_key(body.api_key if body else None)
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key")
    try:
        return await _translate_title_core(article_id, api_key)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.post("/articles/{article_id}/paragraphs/{para_idx}/translate")
async def api_translate_paragraph(article_id: int, para_idx: int, body: Optional[TranslateKeyBody] = None):
    api_key = _api_key(body.api_key if body else None)
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key")
    try:
        return await _translate_paragraph_core(article_id, para_idx, api_key)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# ─────────── Contextual Word Lookup (SSE) ───────────
async def _fetch_context_meaning(
    surface_word: str,
    lemma_guess: str,
    context_sentence: str,
    api_key: str,
) -> Optional[Dict[str, str]]:
    if not context_sentence.strip():
        return None
    prompt = f"目标词：{surface_word}"
    if lemma_guess and lemma_guess.lower() != surface_word.lower():
        prompt += f"（可能原形：{lemma_guess}）"
    prompt += f"\n所在句子：{context_sentence.strip()}"
    try:
        raw, _model = await _call_chat_completion(
            CONTEXT_MEANING_PROMPT,
            prompt,
            api_key=api_key,
            max_tokens=140,
            temperature=0.1,
            json_mode=True,
        )
        obj = _deps["parse_ai_json"](raw)
        cm = str(obj.get("context_meaning") or "").strip()
        if not cm:
            return None
        return {
            "context_meaning": cm[:120],
            "pos_in_context": str(obj.get("pos_in_context") or "").strip()[:40],
            "grammar_hint": str(obj.get("grammar_hint") or "").strip()[:120] if obj.get("grammar_hint") else "",
        }
    except Exception as e:
        logger.warning("Context meaning call failed for %s: %s", surface_word, e)
        return None


@router.post("/articles/{article_id}/word-lookup")
async def api_article_word_lookup(article_id: int, req: WordLookupInArticleRequest, request: Request):
    word = req.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail="查询单词不能为空")
    using_server_key = not (req.api_key and req.api_key.strip())
    api_key = _api_key(req.api_key)
    if not api_key:
        raise HTTPException(status_code=400, detail="缺少 API Key")

    async def event_stream():
        eng = _deps["spanish_engine"]
        norm = _deps["normalize_key"]
        surface_norm = norm(word)

        # 1) Immediate local inflection guess & phonetics (<2ms)
        lemma_guess = ""
        inflection_hint = ""
        phonetic = ""
        syllables = ""
        try:
            ph = eng.analyze_phonetics(word)
            phonetic = ph.get("ipa", "")
            syllables = ph.get("syllables", "")
        except Exception:
            pass
        try:
            rev = eng.guess_inflected_verb(word)
            if rev and rev.get("infinitive"):
                lemma_guess = rev["infinitive"]
                inflection_hint = rev.get("label_zh") or rev.get("tense_zh") or ""
        except Exception:
            pass

        yield _sse(
            "init",
            {
                "surface_word": word,
                "lemma_guess": lemma_guess,
                "inflection_hint": inflection_hint,
                "phonetic": phonetic,
                "syllables": syllables,
            },
        )

        # 2) Check cached context meaning for this exact (article, para, word)
        ctx_cached = await asyncio.to_thread(store.get_word_lookup_cache, article_id, req.para_idx, surface_norm)
        ctx_payload: Optional[Dict[str, str]] = None
        if ctx_cached and ctx_cached.get("context_meaning") and not req.force:
            ctx_payload = {
                "context_meaning": ctx_cached["context_meaning"],
                "pos_in_context": ctx_cached.get("pos_in_context", ""),
                "grammar_hint": ctx_cached.get("grammar_hint", ""),
            }
            yield _sse("context", {**ctx_payload, "cached": True})

        # Launch context-meaning task in parallel if needed
        ctx_task: Optional[asyncio.Task] = None
        if ctx_payload is None and req.context_sentence.strip():
            ctx_task = asyncio.create_task(
                _fetch_context_meaning(word, lemma_guess, req.context_sentence, api_key)
            )

        # 3) Check global vocab_cache (try surface word first, then lemma guess)
        cached = None
        if using_server_key and not req.force:
            cached = await asyncio.to_thread(_deps["cache_get"], word)
            if not cached and lemma_guess and lemma_guess.lower() != word.lower():
                cached = await asyncio.to_thread(_deps["cache_get"], lemma_guess)

        final_lemma = lemma_guess or word
        final_word_data: Optional[Dict[str, Any]] = None

        if cached:
            final_word_data = cached["data"]
            final_lemma = final_word_data.get("word") or final_lemma
            fav = await asyncio.to_thread(_deps["is_favorite"], final_lemma)
            yield _sse("word", {"data": final_word_data, "cached": True, "is_favorite": fav})
            await asyncio.to_thread(_deps["record_history"], word, final_word_data)
        else:
            # Reuse PalabraHub dual-lane CORE + DEEP streaming lookup
            rt = await asyncio.to_thread(_deps["get_runtime_models"])
            job, _is_leader, q = await _deps["acquire_inflight_job"](
                word, api_key, using_server_key, rt["model"], rt["fallback_model"], for_stream=True
            )
            assert q is not None
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    # Check if context task already completed and push it early
                    if ctx_task is not None and ctx_task.done():
                        cres = ctx_task.result()
                        ctx_task = None
                        if cres:
                            ctx_payload = cres
                            yield _sse("context", {**cres, "cached": False})
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=0.35)
                    except asyncio.TimeoutError:
                        if job.done_event.is_set() and q.empty():
                            break
                        continue
                    if item is None:
                        break
                    ev_type, ev_data = item
                    yield _sse(ev_type, ev_data)
                if job.result is not None and job.error is None:
                    final_word_data = job.result
                    final_lemma = final_word_data.get("word") or final_lemma
                    fav = False
                    if final_word_data.get("valid", True) is not False:
                        fav = await asyncio.to_thread(_deps["is_favorite"], final_lemma)
                    yield _sse("word", {"data": final_word_data, "cached": False, "is_favorite": fav})
            finally:
                async with _deps["inflight_lock"]:
                    if q in job.subscribers:
                        job.subscribers.remove(q)
                    if not job.done_event.is_set() and not job.subscribers and job.waiters == 0:
                        job.cancelled = True
                        jobs = _deps["inflight_jobs"]
                        if jobs.get(job.key) is job:
                            jobs.pop(job.key, None)
                        if job.task is not None and not job.task.done():
                            job.task.cancel()

        # 4) Await context task if still running
        if ctx_task is not None:
            try:
                cres = await asyncio.wait_for(ctx_task, timeout=12.0)
                if cres:
                    ctx_payload = cres
                    yield _sse("context", {**cres, "cached": False})
            except Exception as e:
                logger.warning("Awaiting ctx_task failed: %s", e)

        # 5) Persist lookup mark & context meaning into article_word_lookups (NOT vocab_cache!)
        await asyncio.to_thread(
            store.save_word_lookup,
            article_id=article_id,
            para_idx=req.para_idx,
            surface_word=surface_norm,
            lemma_word=final_lemma,
            context_sentence=req.context_sentence,
            context_meaning=(ctx_payload or {}).get("context_meaning", ""),
            pos_in_context=(ctx_payload or {}).get("pos_in_context", ""),
            grammar_hint=(ctx_payload or {}).get("grammar_hint", ""),
        )
        yield _sse("done", {"surface_word": surface_norm, "lemma_word": final_lemma})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
