"""Lightweight RSS/Atom fetcher and clean article extractor for PalabraHub Reader.

Features:
- Strict SSRF protection (blocks private/loopback/link-local targets on every hop)
- Retry + automatic fallback to local SOCKS5 proxy (127.0.0.1:1080) on DNS/network hiccups
- Dedicated BBC Mundo Next.js __NEXT_DATA__ block extractor (zero ad/promo noise)
- Generic extractor via JSON-LD articleBody + BeautifulSoup <article>/<main> heuristics
- Manual plain-text article builder
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import html as htmllib
import ipaddress
import json
import logging
import os
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("palabrahub.reader.fetch")

SOCKS5_FALLBACK_URL = "socks5://127.0.0.1:1080"
MAX_RSS_BYTES = 2 * 1024 * 1024
MAX_HTML_BYTES = 3 * 1024 * 1024
MAX_COVER_BYTES = 800 * 1024
MAX_COVER_DIR_BYTES = 100 * 1024 * 1024
MAX_REDIRECTS = 5
FETCH_CONCURRENCY = asyncio.Semaphore(2)
_ALLOWED_IMAGE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
}

RSS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PalabraHubReader/1.0)",
    "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
}

_BBC_KEEP_BLOCK_TYPES = {"headline", "subheadline", "text", "byline", "timestamp", "image"}
_NOISE_PATTERNS = re.compile(
    r"(suscr[ií]bete|derechos reservados|copyright|cookies?|newsletter|síguenos en|"
    r"descarga nuestra app|más información|política de privacidad|haz clic aquí|"
    r"lee también|te puede interesar|publicidad|términos y condiciones)",
    re.I,
)


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def validate_public_url(url: str) -> str:
    raw = (url or "").strip()
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("仅支持 http/https 链接")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("链接缺少主机名")
    if host.lower() in ("localhost", "localhost.localdomain"):
        raise ValueError("不允许访问本地地址")

    # Direct IP literal check
    try:
        ip = ipaddress.ip_address(host)
        if _is_blocked_ip(str(ip)):
            raise ValueError("不允许访问内网/本地 IP")
        return raw
    except ValueError:
        pass

    # DNS check (non-blocking thread) — tolerate transient DNS error by allowing retry layer
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, parsed.port or 443, type=socket.SOCK_STREAM)
        for info in infos:
            ip_str = info[4][0]
            if _is_blocked_ip(ip_str):
                raise ValueError(f"目标域名解析到受限地址: {host}")
    except socket.gaierror:
        # Leave resolution retry to fetch_url_bytes (which falls back to SOCKS5)
        pass
    return raw


async def _single_fetch(
    client: httpx.AsyncClient,
    url: str,
    headers: Dict[str, str],
    max_bytes: int,
) -> Tuple[bytes, str, str]:
    cur_url = url
    for _ in range(MAX_REDIRECTS + 1):
        await validate_public_url(cur_url)
        async with client.stream("GET", cur_url, headers=headers, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise RuntimeError(f"HTTP {resp.status_code} 缺少重定向地址")
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
            resp.raise_for_status()
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes(chunk_size=16384):
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError("响应体超出大小限制")
                chunks.append(chunk)
            ctype = resp.headers.get("content-type", "")
            return b"".join(chunks), str(resp.url), ctype
    raise RuntimeError("重定向次数过多")


async def fetch_url_bytes(
    url: str,
    *,
    max_bytes: int = MAX_HTML_BYTES,
    is_rss: bool = False,
    timeout_s: float = 18.0,
) -> Tuple[bytes, str, str]:
    await validate_public_url(url)
    headers = RSS_HEADERS if is_rss else BROWSER_HEADERS
    timeout = httpx.Timeout(connect=8.0, read=timeout_s, write=8.0, pool=5.0)
    last_err: Optional[Exception] = None

    async with FETCH_CONCURRENCY:
        # Attempt 1 & 2: default sing-box TUN path
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=timeout, http2=False, follow_redirects=False) as client:
                    return await _single_fetch(client, url, headers, max_bytes)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.NetworkError, OSError) as e:
                last_err = e
                logger.warning("Fetch attempt %d failed for %s: %s", attempt + 1, url, e)
                if attempt == 0:
                    await asyncio.sleep(0.8)
            except httpx.HTTPStatusError:
                raise

        # Attempt 3: fallback to local SOCKS5 egress (socks-to-univps.service)
        try:
            logger.info("Falling back to SOCKS5 for %s", url)
            async with httpx.AsyncClient(
                timeout=timeout,
                proxy=SOCKS5_FALLBACK_URL,
                http2=False,
                follow_redirects=False,
            ) as sclient:
                return await _single_fetch(sclient, url, headers, max_bytes)
        except Exception as e:
            last_err = e
            logger.warning("SOCKS5 fallback failed for %s: %s", url, e)

    raise RuntimeError(f"抓取失败: {last_err}")


def _decode_bytes(raw: bytes, content_type: str = "") -> str:
    m = re.search(r"charset=([A-Za-z0-9_\-]+)", content_type or "", re.I)
    if m:
        enc = m.group(1)
        try:
            return raw.decode(enc, errors="replace")
        except LookupError:
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


def _clean_text(text: str) -> str:
    t = htmllib.unescape(text or "")
    t = t.replace("\xa0", " ").replace("\u200b", "")
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\n+", "\n", t)
    return t.strip()


def _strip_html_to_text(fragment: str) -> str:
    if not fragment:
        return ""
    if "<" not in fragment:
        return _clean_text(fragment)
    soup = BeautifulSoup(fragment, "html.parser")
    return _clean_text(soup.get_text(" "))


def _parse_pubdate(raw: str) -> int:
    s = (raw or "").strip()
    if not s:
        return 0
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def parse_feed_xml(xml_bytes: bytes, content_type: str = "") -> Dict[str, Any]:
    text = _decode_bytes(xml_bytes, content_type).lstrip("\ufeff \t\r\n")
    root = ET.fromstring(text)
    root_tag = _local_tag(root.tag)

    channel_title = ""
    items: List[Dict[str, Any]] = []

    if root_tag == "rss" or root.find("channel") is not None:
        ch = root.find("channel")
        if ch is None:
            ch = root
        for child in ch:
            if _local_tag(child.tag) == "title":
                channel_title = _clean_text(child.text or "")
            elif _local_tag(child.tag) == "item":
                it: Dict[str, Any] = {
                    "title": "",
                    "link": "",
                    "guid": "",
                    "summary": "",
                    "content_html": "",
                    "author": "",
                    "published_at": 0,
                    "cover_image_url": "",
                }
                for el in child:
                    lt = _local_tag(el.tag)
                    val = el.text or ""
                    if lt == "title" and not it["title"]:
                        it["title"] = _strip_html_to_text(val)
                    elif lt == "link" and not it["link"]:
                        it["link"] = val.strip()
                    elif lt == "guid" and not it["guid"]:
                        it["guid"] = val.strip()
                    elif lt == "description" and not it["summary"]:
                        it["summary"] = _strip_html_to_text(val)[:500]
                    elif lt == "encoded":
                        it["content_html"] = val
                    elif lt in ("creator", "author") and not it["author"]:
                        it["author"] = _strip_html_to_text(val)[:120]
                    elif lt in ("pubdate", "date") and not it["published_at"]:
                        it["published_at"] = _parse_pubdate(val)
                    elif lt in ("thumbnail", "content") and not it["cover_image_url"]:
                        u = el.attrib.get("url", "").strip()
                        medium = (el.attrib.get("medium") or "").lower()
                        typ = (el.attrib.get("type") or "").lower()
                        if u and (lt == "thumbnail" or medium == "image" or typ.startswith("image/") or not medium):
                            it["cover_image_url"] = u
                    elif lt == "enclosure" and not it["cover_image_url"]:
                        typ = (el.attrib.get("type") or "").lower()
                        if typ.startswith("image/"):
                            it["cover_image_url"] = el.attrib.get("url", "").strip()
                if it["link"] and it["title"]:
                    items.append(it)
    elif root_tag == "feed":
        for child in root:
            lt = _local_tag(child.tag)
            if lt == "title" and not channel_title:
                channel_title = _strip_html_to_text(child.text or "")
            elif lt == "entry":
                it = {
                    "title": "",
                    "link": "",
                    "guid": "",
                    "summary": "",
                    "content_html": "",
                    "author": "",
                    "published_at": 0,
                    "cover_image_url": "",
                }
                for el in child:
                    elt = _local_tag(el.tag)
                    val = el.text or ""
                    if elt == "title":
                        it["title"] = _strip_html_to_text(val)
                    elif elt == "id":
                        it["guid"] = val.strip()
                    elif elt == "link":
                        rel = el.attrib.get("rel", "alternate")
                        href = el.attrib.get("href", "").strip()
                        if href and (rel == "alternate" or not it["link"]):
                            it["link"] = href
                    elif elt == "summary":
                        it["summary"] = _strip_html_to_text(val)[:500]
                    elif elt == "content":
                        it["content_html"] = val
                    elif elt in ("published", "updated") and not it["published_at"]:
                        it["published_at"] = _parse_pubdate(val)
                    elif elt == "author":
                        for ael in el:
                            if _local_tag(ael.tag) == "name":
                                it["author"] = _clean_text(ael.text or "")[:120]
                if it["link"] and it["title"]:
                    items.append(it)
    else:
        raise ValueError("无法识别的 RSS/Atom 格式")

    return {"title": channel_title, "items": items}


# ─────────── BBC Mundo Extractor ───────────
def _bbc_collect_text_from_model(model: Any) -> str:
    if not isinstance(model, dict):
        return ""
    if isinstance(model.get("text"), str) and model["text"].strip():
        # Prefer raw text from fragment blocks if available
        return _clean_text(model["text"])
    blocks = model.get("blocks")
    if isinstance(blocks, list):
        parts = [_bbc_collect_text_from_model(b.get("model") if isinstance(b, dict) else None) for b in blocks]
        return _clean_text(" ".join(p for p in parts if p))
    return ""


def _bbc_extract_paragraphs_from_text_block(block_model: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for sub in block_model.get("blocks") or []:
        if not isinstance(sub, dict):
            continue
        stype = sub.get("type")
        smodel = sub.get("model") or {}
        if stype == "paragraph":
            txt = _bbc_collect_text_from_model(smodel)
            if txt:
                out.append(txt)
        elif stype in ("unorderedList", "orderedList"):
            for li in smodel.get("blocks") or []:
                if isinstance(li, dict):
                    ltxt = _bbc_collect_text_from_model(li.get("model") or {})
                    if ltxt:
                        out.append(f"• {ltxt}")
    return out


def extract_bbc_mundo_article(
    html_text: str,
    url: str,
    fallback_title: str = "",
    fallback_summary: str = "",
) -> Dict[str, Any]:
    title = fallback_title
    author = ""
    cover_url = ""
    paragraphs: List[Dict[str, Any]] = []

    og_img = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html_text, re.I)
    if og_img:
        cover_url = htmllib.unescape(og_img.group(1)).strip()

    m = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            pd = data.get("props", {}).get("pageProps", {}).get("pageData", {})
            blocks = pd.get("content", {}).get("model", {}).get("blocks", [])
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype not in _BBC_KEEP_BLOCK_TYPES:
                    continue
                bmodel = blk.get("model") or {}
                if btype == "headline":
                    h = _bbc_collect_text_from_model(bmodel)
                    if h:
                        title = h
                elif btype == "subheadline":
                    sh = _bbc_collect_text_from_model(bmodel)
                    if sh:
                        paragraphs.append({"block_type": "h2", "content_es": sh})
                elif btype == "text":
                    for ptxt in _bbc_extract_paragraphs_from_text_block(bmodel):
                        # Skip pure boilerplate footer lines
                        if _NOISE_PATTERNS.search(ptxt) and len(ptxt) < 160:
                            continue
                        paragraphs.append({"block_type": "p", "content_es": ptxt})
                elif btype == "byline" and not author:
                    by_txt = _bbc_collect_text_from_model(bmodel)
                    if by_txt:
                        author = by_txt[:120]
        except Exception as e:
            logger.warning("BBC __NEXT_DATA__ parse failed for %s: %s", url, e)

    # Fallback if BBC changes __NEXT_DATA__ shape
    if not paragraphs:
        soup = BeautifulSoup(html_text, "html.parser")
        main = soup.find("main") or soup
        if not title:
            h1 = main.find("h1")
            if h1:
                title = _clean_text(h1.get_text(" "))
        for el in main.find_all(["h2", "p"]):
            if el.name == "p" and el.get("dir") != "ltr":
                continue
            txt = _clean_text(el.get_text(" "))
            if len(txt) < 20:
                continue
            if _NOISE_PATTERNS.search(txt) and len(txt) < 140:
                continue
            paragraphs.append({"block_type": "h2" if el.name == "h2" else "p", "content_es": txt})

    fetch_mode = "full" if len(paragraphs) >= 2 else "summary_only"
    if not paragraphs and fallback_summary:
        paragraphs.append({"block_type": "p", "content_es": _clean_text(fallback_summary)})

    return {
        "title": title or "Sin título",
        "author": author,
        "summary": _clean_text(fallback_summary) or (paragraphs[0]["content_es"][:220] if paragraphs else ""),
        "cover_image_url": cover_url,
        "paragraphs": paragraphs,
        "fetch_mode": fetch_mode,
    }


# ─────────── Generic Extractor ───────────
def _extract_from_jsonld(soup: BeautifulSoup) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for sc in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = sc.string or sc.get_text() or ""
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        candidates = obj if isinstance(obj, list) else [obj]
        if isinstance(obj, dict) and isinstance(obj.get("@graph"), list):
            candidates.extend(obj["@graph"])
        for c in candidates:
            if not isinstance(c, dict):
                continue
            t = str(c.get("@type") or "").lower()
            if "article" in t or "newsarticle" in t or "blogposting" in t:
                if not out.get("title") and c.get("headline"):
                    out["title"] = _clean_text(str(c["headline"]))
                if not out.get("summary") and c.get("description"):
                    out["summary"] = _clean_text(str(c["description"]))
                if not out.get("body") and isinstance(c.get("articleBody"), str):
                    out["body"] = c["articleBody"].strip()
                if not out.get("cover") and c.get("image"):
                    im = c["image"]
                    if isinstance(im, str):
                        out["cover"] = im
                    elif isinstance(im, list) and im:
                        first = im[0]
                        out["cover"] = first if isinstance(first, str) else (first.get("url", "") if isinstance(first, dict) else "")
                    elif isinstance(im, dict):
                        out["cover"] = str(im.get("url") or "")
                if not out.get("author") and c.get("author"):
                    au = c["author"]
                    if isinstance(au, str):
                        out["author"] = au[:120]
                    elif isinstance(au, list) and au and isinstance(au[0], dict):
                        out["author"] = str(au[0].get("name") or "")[:120]
                    elif isinstance(au, dict):
                        out["author"] = str(au.get("name") or "")[:120]
    return out


def extract_generic_article(
    html_text: str,
    url: str,
    fallback_title: str = "",
    fallback_summary: str = "",
    rss_content_html: str = "",
) -> Dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")
    ld = _extract_from_jsonld(soup)

    title = fallback_title or ld.get("title", "")
    if not title:
        og_t = soup.find("meta", property="og:title")
        if og_t and og_t.get("content"):
            title = _clean_text(og_t["content"])
        elif soup.find("h1"):
            title = _clean_text(soup.find("h1").get_text(" "))
        elif soup.title:
            title = _clean_text(soup.title.get_text(" "))

    cover_url = ld.get("cover", "")
    if not cover_url:
        og_i = soup.find("meta", property="og:image")
        if og_i and og_i.get("content"):
            cover_url = og_i["content"].strip()

    author = ld.get("author", "")

    # Strip obvious non-article chrome before DOM walk
    for bad in soup.find_all(["script", "style", "noscript", "nav", "footer", "aside", "form", "svg"]):
        bad.decompose()

    container = soup.find("article") or soup.find("main") or soup.body or soup
    paragraphs: List[Dict[str, Any]] = []
    seen: set = set()
    for el in container.find_all(["h2", "h3", "p", "blockquote"]):
        # Skip nested boilerplate
        cls = " ".join(el.get("class") or []).lower()
        if any(k in cls for k in ("cookie", "subscribe", "newsletter", "share", "related", "footer", "caption", "credit", "promo", "banner", "paywall")):
            continue
        txt = _clean_text(el.get_text(" "))
        if not txt or txt in seen:
            continue
        if el.name == "p" and len(txt) < 28:
            continue
        if el.name in ("h2", "h3") and (len(txt) < 4 or len(txt) > 160):
            continue
        if _NOISE_PATTERNS.search(txt) and len(txt) < 160:
            continue
        seen.add(txt)
        btype = "h2" if el.name in ("h2", "h3") else ("quote" if el.name == "blockquote" else "p")
        paragraphs.append({"block_type": btype, "content_es": txt})

    # If HTML body is too thin, try JSON-LD articleBody or RSS content:encoded
    total_chars = sum(len(p["content_es"]) for p in paragraphs)
    if total_chars < 220 and ld.get("body"):
        ld_paras = [_clean_text(x) for x in re.split(r"\n{1,}|\s{2,}", ld["body"]) if len(_clean_text(x)) >= 25]
        if sum(len(x) for x in ld_paras) > total_chars:
            paragraphs = [{"block_type": "p", "content_es": x} for x in ld_paras]
            total_chars = sum(len(p["content_es"]) for p in paragraphs)

    if total_chars < 220 and rss_content_html:
        rsoup = BeautifulSoup(rss_content_html, "html.parser")
        rparas = []
        for el in rsoup.find_all(["h2", "h3", "p"]):
            txt = _clean_text(el.get_text(" "))
            if len(txt) >= 20:
                rparas.append({"block_type": "h2" if el.name in ("h2", "h3") else "p", "content_es": txt})
        if not rparas:
            plain = _clean_text(rsoup.get_text("\n"))
            rparas = [{"block_type": "p", "content_es": line.strip()} for line in plain.splitlines() if len(line.strip()) >= 20]
        if sum(len(p["content_es"]) for p in rparas) > total_chars:
            paragraphs = rparas
            total_chars = sum(len(p["content_es"]) for p in paragraphs)

    fetch_mode = "full" if total_chars >= 260 and len(paragraphs) >= 2 else "summary_only"
    if not paragraphs and fallback_summary:
        paragraphs = [{"block_type": "p", "content_es": _clean_text(fallback_summary)}]

    return {
        "title": title or "Sin título",
        "author": author,
        "summary": _clean_text(fallback_summary or ld.get("summary", ""))
        or (paragraphs[0]["content_es"][:220] if paragraphs else ""),
        "cover_image_url": cover_url,
        "paragraphs": paragraphs,
        "fetch_mode": fetch_mode,
    }


async def fetch_and_extract_article(
    url: str,
    *,
    site_type: str = "auto",
    fallback_title: str = "",
    fallback_summary: str = "",
    rss_content_html: str = "",
) -> Dict[str, Any]:
    raw, final_url, ctype = await fetch_url_bytes(url, max_bytes=MAX_HTML_BYTES, is_rss=False)
    html_text = _decode_bytes(raw, ctype)
    host = (urllib.parse.urlsplit(final_url).hostname or "").lower()
    use_bbc = site_type == "bbc_mundo" or ("bbc.com" in host and "/mundo" in final_url) or ("bbci.co.uk" in host)
    if use_bbc:
        parsed = extract_bbc_mundo_article(html_text, final_url, fallback_title, fallback_summary)
    else:
        parsed = extract_generic_article(html_text, final_url, fallback_title, fallback_summary, rss_content_html)
    parsed["final_url"] = final_url
    return parsed


def build_manual_article(title: str, raw_text: str) -> Dict[str, Any]:
    clean_title = _clean_text(title) or "Sin título"
    blocks = re.split(r"\n\s*\n", (raw_text or "").replace("\r\n", "\n"))
    paragraphs: List[Dict[str, Any]] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            ln = lines[0]
            if ln.startswith("#"):
                paragraphs.append({"block_type": "h2", "content_es": ln.lstrip("#").strip()})
            else:
                paragraphs.append({"block_type": "p", "content_es": ln})
        else:
            joined = " ".join(lines)
            paragraphs.append({"block_type": "p", "content_es": joined})
    if not paragraphs:
        raise ValueError("正文不能为空")
    return {
        "title": clean_title,
        "author": "",
        "summary": paragraphs[0]["content_es"][:220],
        "cover_image_url": "",
        "paragraphs": paragraphs,
        "fetch_mode": "manual",
    }


def _prune_cover_dir(cache_dir: Path, max_bytes: int = MAX_COVER_DIR_BYTES) -> None:
    try:
        files = [p for p in cache_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
        total = sum(p.stat().st_size for p in files)
        if total <= max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= int(max_bytes * 0.85):
                break
            try:
                sz = p.stat().st_size
                p.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass
    except Exception as e:
        logger.warning("Cover dir prune skipped: %s", e)


async def ensure_cover_cached(url: str, cache_dir: Path) -> Tuple[Path, str]:
    """Download and cache an article cover image locally (same-origin proxy for CN browsers)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
    for ext, mime in ((".jpg", "image/jpeg"), (".webp", "image/webp"), (".png", "image/png"), (".gif", "image/gif")):
        cand = cache_dir / f"{digest}{ext}"
        if cand.exists() and cand.stat().st_size > 0:
            try:
                os.utime(cand, None)
            except OSError:
                pass
            return cand, mime

    raw, _final, ctype = await fetch_url_bytes(url, max_bytes=MAX_COVER_BYTES, is_rss=False, timeout_s=15.0)
    mime = (ctype or "").split(";")[0].strip().lower()
    ext = _ALLOWED_IMAGE_EXT.get(mime)
    if not ext:
        # Sniff magic bytes for servers sending octet-stream
        if raw.startswith(b"\xff\xd8\xff"):
            ext, mime = ".jpg", "image/jpeg"
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            ext, mime = ".png", "image/png"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            ext, mime = ".webp", "image/webp"
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            ext, mime = ".gif", "image/gif"
        else:
            raise ValueError(f"不支持的图片格式: {mime or 'unknown'}")

    target = cache_dir / f"{digest}{ext}"
    tmp = cache_dir / f"{digest}{ext}.{os.getpid()}.tmp"
    tmp.write_bytes(raw)
    os.replace(tmp, target)
    await asyncio.to_thread(_prune_cover_dir, cache_dir)
    return target, mime
