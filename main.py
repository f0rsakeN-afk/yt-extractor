from __future__ import annotations

import os
import json
import asyncio
import re
import time
import random
import threading
from urllib.parse import urlparse, urlencode
from urllib.request import urlopen
from typing import Optional, List, Dict, Any, Set, Tuple, Union, Callable
from datetime import datetime
from contextlib import asynccontextmanager
from functools import reduce
from collections import defaultdict
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
import uvicorn

try:
    from load_env import load_env_file
    load_env_file()
except ImportError:
    pass

@dataclass
class AppConfig:
    cache_size: int = 500
    max_concurrent: int = 20
    retry_attempts: int = 3
    retry_min_wait: float = 1.0
    retry_max_wait: float = 8.0

    @classmethod
    def from_env(cls) -> AppConfig:
        return cls(
            cache_size=int(os.getenv("CACHE_SIZE", 500)),
            max_concurrent=int(os.getenv("MAX_CONCURRENT", 20)),
            retry_attempts=int(os.getenv("RETRY_ATTEMPTS", 3)),
        )

CONFIG = AppConfig.from_env()

class LanguageRegistry:
    """
    Trie-like structure for O(k) language lookup.
    """
    _FALLBACKS: Dict[str, Tuple[str, ...]] = {
        'en': ('en-US', 'en-GB', 'en-CA', 'en-AU'),
        'es': ('es-ES', 'es-MX', 'es-CO', 'es-AR'),
        'fr': ('fr-FR', 'fr-CA', 'fr-BE'),
        'de': ('de-DE', 'de-AT', 'de-CH'),
        'pt': ('pt-BR', 'pt-PT'),
        'it': ('it-IT',),
        'ja': ('ja-JP',),
        'ko': ('ko-KR',),
        'zh': ('zh-CN', 'zh-TW', 'zh-HK'),
        'hi': ('hi-IN',),
        'ar': ('ar-SA', 'ar-EG', 'ar-AE'),
        'ru': ('ru-RU',),
        'nl': ('nl-NL', 'nl-BE'),
    }

    def __init__(self) -> None:
        self._exact: Dict[str, str] = {}
        self._prefixes: Dict[str, Set[str]] = defaultdict(set)

    def register(self, code: str) -> None:
        normalized = code.lower()
        self._exact[normalized] = code
        parts = code.split('-')
        prefix = parts[0].lower()
        self._prefixes[prefix].add(code)

    def resolve(self, requested: str) -> Tuple[str, Tuple[str, ...]]:
        lower = requested.lower()
        if lower in self._exact:
            exact = self._exact[lower]
            fallbacks = self._FALLBACKS.get(lower, ())
            return (exact, fallbacks)

        parts = requested.split('-')
        prefix = parts[0].lower()
        if prefix in self._prefixes:
            candidates = self._prefixes[prefix]
            if candidates:
                first = next(iter(candidates))
                return (first, self._FALLBACKS.get(prefix, ()))

        return (requested, ())

class LRUCache:
    class Node:
        __slots__ = ('key', 'value', 'prev', 'next')

        def __init__(self, key: Optional[str], value: Any) -> None:
            self.key: Optional[str] = key
            self.value: Any = value
            self.prev: Optional[LRUCache.Node] = None
            self.next: Optional[LRUCache.Node] = None

    def __init__(self, maxsize: int = 200) -> None:
        self._head: LRUCache.Node = LRUCache.Node(None, None)
        self._tail: LRUCache.Node = LRUCache.Node(None, None)
        self._head.next = self._tail
        self._tail.prev = self._head
        self._cache: Dict[str, LRUCache.Node] = {}
        self._lock: threading.RLock = threading.RLock()
        self._maxsize: int = maxsize
        self._hits: int = 0
        self._misses: int = 0

    def _remove(self, node: LRUCache.Node) -> None:
        node.prev.next = node.next
        node.next.prev = node.prev

    def _insert_front(self, node: LRUCache.Node) -> None:
        node.next = self._head.next
        node.prev = self._head
        self._head.next.prev = node
        self._head.next = node

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key in self._cache:
                node = self._cache[key]
                self._remove(node)
                self._insert_front(node)
                self._hits += 1
                return node.value
            self._misses += 1
            return None

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if key in self._cache:
                node = self._cache[key]
                node.value = value
                self._remove(node)
                self._insert_front(node)
            else:
                if len(self._cache) >= self._maxsize:
                    lru = self._tail.prev
                    self._remove(lru)
                    if lru.key:
                        del self._cache[lru.key]
                node = LRUCache.Node(key, value)
                self._cache[key] = node
                self._insert_front(node)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {"hits": self._hits, "misses": self._misses, "size": len(self._cache)}


_TRANSCRIPT_CACHE = LRUCache(maxsize=CONFIG.cache_size)



class VideoIDParser:
    """
    Optimized URL parser with compiled regex patterns.
    """
    _SHORT_RE = re.compile(r'^([a-zA-Z0-9_-]{11})$')
    _EMBED_RE = re.compile(r'/(?:embed|v)/([a-zA-Z0-9_-]{11})')
    _WATCH_RE = re.compile(r'[?&]v=([a-zA-Z0-9_-]{11})')

    def parse(self, url: str) -> Optional[str]:
        if not url:
            return None

        parsed = urlparse(url)
        hostname = parsed.hostname or ''

        if hostname == 'youtu.be':
            path = parsed.path
            if path and len(path) > 1:
                video_id = path[1:]
                if self._SHORT_RE.match(video_id):
                    return video_id

        if hostname in ('www.youtube.com', 'youtube.com', 'm.youtube.com'):
            path = parsed.path

            if path == '/watch':
                match = self._WATCH_RE.search(parsed.query)
                if match:
                    return match.group(1)

            if path.startswith('/embed/') or path.startswith('/v/'):
                match = self._EMBED_RE.match(path)
                if match:
                    return match.group(1)

        return None



def _get_api_instance() -> Any:
    """Lazy import to avoid obvious API usage."""
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api.proxies import WebshareProxyConfig

    username = os.getenv("WEBSHARE_PROXY_USERNAME")
    password = os.getenv("WEBSHARE_PROXY_PASSWORD")

    if username and password:
        proxy_config = WebshareProxyConfig(
            proxy_username=username,
            proxy_password=password,
            filter_ip_locations=["de", "us"],
        )
        return YouTubeTranscriptApi(proxy_config=proxy_config)

    return YouTubeTranscriptApi()


@dataclass
class TranscriptSegment:
    start: float
    duration: float
    text: str

    @classmethod
    def from_api_segment(cls, seg: Any) -> TranscriptSegment:
        return cls(
            start=float(seg.start),
            duration=float(seg.duration),
            text=str(seg.text)
        )


@dataclass
class TranscriptResult:
    segments: List[TranscriptSegment]
    languages: List[str]
    language_used: str
    is_generated: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "language_used": self.language_used,
            "is_generated": self.is_generated,
            "available_languages": self.languages,
            "segment_count": len(self.segments),
            "duration_seconds": sum(s.duration for s in self.segments),
        }


def _fetch_transcript_impl(
    video_id: str,
    languages: Optional[Tuple[str, ...]] = None
) -> Dict[str, Any]:
    api = _get_api_instance()
    transcript_list = list(api.list(video_id))

    if not transcript_list:
        return {"error": "No transcripts available", "languages": []}

    registry = LanguageRegistry()
    for t in transcript_list:
        registry.register(t.language_code)

    manual: List[Any] = []
    auto: List[Any] = []

    for t in transcript_list:
        if t.is_generated:
            auto.append(t)
        else:
            manual.append(t)

    preferred = manual if manual else auto

    if not preferred:
        return {"error": "No transcripts found", "languages": []}

    target_languages: List[str] = []
    if languages:
        for lang in languages:
            exact, fallbacks = registry.resolve(lang)
            target_languages.append(exact)
            target_languages.extend(fallbacks)

    fetched: Any = None
    lang_used: Optional[str] = None
    is_gen: bool = False

    if target_languages:
        for lang in target_languages:
            for t in preferred:
                if t.language_code == lang:
                    fetched = api.fetch(video_id, languages=[lang])
                    lang_used = lang
                    is_gen = t.is_generated
                    break
            if fetched:
                break

    if not fetched:
        first = preferred[0]
        fetched = api.fetch(video_id, languages=[first.language_code])
        lang_used = first.language_code
        is_gen = first.is_generated

    segments = [TranscriptSegment.from_api_segment(s) for s in fetched]

    return {
        "segments": segments,
        "languages": [t.language_code for t in transcript_list],
        "language_used": lang_used,
        "is_generated": is_gen,
    }


def _compute_cache_key(video_id: str, languages: Optional[Tuple[str, ...]]) -> str:
    lang_part = "_".join(sorted(languages)) if languages else "any"
    return f"{video_id}:{lang_part}"


def _fetch_with_retry(
    video_id: str,
    languages: Optional[List[str]] = None
) -> Dict[str, Any]:
    languages_tuple: Optional[Tuple[str, ...]] = tuple(languages) if languages else None
    cache_key = _compute_cache_key(video_id, languages_tuple)

    cached = _TRANSCRIPT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    last_error: Optional[str] = None

    for attempt in range(CONFIG.retry_attempts):
        try:
            result = _fetch_transcript_impl(video_id, languages_tuple)

            if "error" not in result:
                _TRANSCRIPT_CACHE.set(cache_key, result)
                return result

            last_error = result.get("error", "Unknown error")

            if "not" in last_error.lower() or "no transcript" in last_error.lower():
                break

        except Exception as e:
            last_error = str(e)

        if attempt < CONFIG.retry_attempts - 1:
            wait_time = CONFIG.retry_min_wait * (2 ** attempt)
            wait_time += random.uniform(0, 1)
            wait_time = min(wait_time, CONFIG.retry_max_wait)
            time.sleep(wait_time)

    return {"error": last_error or "Failed after retries", "languages": []}


async def _fetch_async(
    video_id: str,
    languages: Optional[List[str]] = None
) -> Dict[str, Any]:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _fetch_with_retry, video_id, languages)



def _format_plain_text(segments: List[TranscriptSegment]) -> str:
    return " ".join(s.text for s in segments)


def _format_srt(segments: List[TranscriptSegment]) -> str:
    output: List[str] = []
    for i, seg in enumerate(segments, 1):
        start_ts = _format_timestamp_srt(seg.start)
        end_ts = _format_timestamp_srt(seg.start + seg.duration)
        output.append(f"{i}\n{start_ts} --> {end_ts}\n{seg.text}\n")
    return "\n".join(output)


def _format_vtt(segments: List[TranscriptSegment]) -> str:
    output: List[str] = ["WEBVTT\n"]
    for seg in segments:
        start_ts = _format_timestamp_vtt(seg.start)
        end_ts = _format_timestamp_vtt(seg.start + seg.duration)
        output.append(f"{start_ts} --> {end_ts}\n{seg.text}\n")
    return "\n".join(output)


def _format_timestamp_srt(seconds: float) -> str:
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_timestamp_vtt(seconds: float) -> str:
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{millis:03d}"



class SearchIndex:
    """
    Inverted index for fast text search.
    """
    _instance: Optional[SearchIndex] = None

    def __new__(cls) -> SearchIndex:
        if cls._instance is None:
            instance = super().__new__(cls)
            instance._index = defaultdict(list)
            instance._doc_lengths: Dict[str, int] = {}
            cls._instance = instance
        return cls._instance

    def clear(self) -> None:
        self._index.clear()
        self._doc_lengths.clear()

    def build_index(self, doc_id: str, text: str) -> None:
        words = re.findall(r'\w+', text.lower())
        self._doc_lengths[doc_id] = len(words)
        for pos, word in enumerate(words):
            self._index[word].append((doc_id, pos))

    def search(
        self,
        query: str,
        case_sensitive: bool = False
    ) -> Dict[str, Any]:
        query_words = query.split() if case_sensitive else query.lower().split()

        if not query_words:
            return {"doc_ids": [], "positions": {}}

        doc_sets: List[Set[str]] = []
        for word in query_words:
            key = word if case_sensitive else word.lower()
            if key not in self._index:
                return {"doc_ids": [], "positions": {}}
            doc_sets.append({doc_id for doc_id, _ in self._index[key]})

        if not doc_sets:
            return {"doc_ids": [], "positions": {}}

        common_docs = reduce(lambda a, b: a & b, doc_sets)

        positions: Dict[str, List[int]] = {}
        for doc_id in common_docs:
            doc_positions: List[int] = []
            for word in query_words:
                key = word if case_sensitive else word.lower()
                doc_positions.extend(
                    pos for doc_id_match, pos in self._index[key]
                    if doc_id_match == doc_id
                )
            positions[doc_id] = sorted(set(doc_positions))

        return {"doc_ids": list(common_docs), "positions": positions}



_VIDEO_DATA_PARSER = VideoIDParser()


def _fetch_video_metadata(video_id: str) -> Dict[str, Any]:
    params = {"format": "json", "url": f"https://www.youtube.com/watch?v={video_id}"}
    full_url = "https://www.youtube.com/oembed?" + urlencode(params)

    with urlopen(full_url, timeout=5) as response:
        data = json.loads(response.read().decode())
        return data

@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Starting...")
    yield
    print("Shutting down")


app = FastAPI(
    title="video content",
    description="video context extractor",
    version="2.0",
    lifespan=lifespan
)



class ContentRequest(BaseModel):
    url: str
    languages: Optional[List[str]] = None


class FormatRequest(BaseModel):
    url: str
    languages: Optional[List[str]] = None
    format: str = "text"


class BatchRequest(BaseModel):
    urls: List[str]
    languages: Optional[List[str]] = None
    concurrent: bool = True


class SearchRequest(BaseModel):
    urls: List[str]
    query: str
    languages: Optional[List[str]] = None


@app.post("/video-data")
async def get_video_data(request: ContentRequest) -> Dict[str, Any]:
    video_id = _VIDEO_DATA_PARSER.parse(request.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid URL")

    try:
        data = _fetch_video_metadata(video_id)
        return {
            "title": data.get("title"),
            "author": data.get("author_name"),
            "thumbnail": data.get("thumbnail_url"),
            "duration": None,
        }
    except Exception:
        raise HTTPException(status_code=404, detail="Video not found")


@app.post("/captions")
async def get_captions(request: FormatRequest) -> Dict[str, Any]:
    video_id = _VIDEO_DATA_PARSER.parse(request.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid URL")

    if request.format not in ("text", "srt", "vtt"):
        raise HTTPException(status_code=400, detail="Invalid format. Use: text, srt, vtt")

    result = await _fetch_async(video_id, request.languages)

    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])

    segments = result["segments"]

    if request.format == "srt":
        formatted = _format_srt(segments)
    elif request.format == "vtt":
        formatted = _format_vtt(segments)
    else:
        formatted = _format_plain_text(segments)

    return {
        "content": formatted,
        "language": result["language_used"],
        "is_generated": result["is_generated"],
        "languages": result["languages"],
        "duration": sum(s.duration for s in segments),
        "word_count": len(formatted.split()),
    }


@app.post("/captions-structured")
async def get_captions_structured(request: ContentRequest) -> Dict[str, Any]:
    video_id = _VIDEO_DATA_PARSER.parse(request.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid URL")

    result = await _fetch_async(video_id, request.languages)

    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])

    segments = result["segments"]

    return {
        "language": result["language_used"],
        "is_generated": result["is_generated"],
        "languages": result["languages"],
        "segments": [
            {"start": s.start, "duration": s.duration, "text": s.text}
            for s in segments
        ],
        "duration": sum(s.duration for s in segments),
    }


@app.post("/timestamps")
async def get_timestamps(request: ContentRequest) -> Dict[str, Any]:
    video_id = _VIDEO_DATA_PARSER.parse(request.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid URL")

    result = await _fetch_async(video_id, request.languages)

    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])

    segments = result["segments"]
    timestamps = [
        f"{int(s.start // 60)}:{int(s.start % 60):02d} - {s.text}"
        for s in segments
    ]

    return {
        "language": result["language_used"],
        "timestamps": timestamps,
    }


@app.post("/languages")
async def get_available_languages(request: ContentRequest) -> Dict[str, Any]:
    video_id = _VIDEO_DATA_PARSER.parse(request.url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid URL")

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        lambda: _fetch_transcript_impl(video_id, None)
    )

    api = _get_api_instance()
    transcript_list = list(api.list(video_id))

    manual: List[Dict[str, str]] = []
    auto: List[Dict[str, str]] = []

    for t in transcript_list:
        info = {"code": t.language_code, "name": t.language}
        if t.is_generated:
            auto.append(info)
        else:
            manual.append(info)

    return {
        "manual": manual,
        "auto_generated": auto,
        "all": [{"code": t.language_code, "name": t.language} for t in transcript_list],
    }


@app.post("/batch")
async def batch_transcripts(request: BatchRequest) -> Dict[str, Any]:
    if not request.urls:
        raise HTTPException(status_code=400, detail="No URLs provided")

    if len(request.urls) > 100:
        raise HTTPException(status_code=400, detail="Max 100 URLs per batch")

    semaphore = asyncio.Semaphore(CONFIG.max_concurrent)

    async def fetch_one(url: str) -> Dict[str, Any]:
        async with semaphore:
            video_id = _VIDEO_DATA_PARSER.parse(url)
            if not video_id:
                return {"url": url, "success": False, "error": "Invalid URL"}

            result = await _fetch_async(video_id, request.languages)

            if "error" in result:
                return {"url": url, "success": False, "error": result["error"]}

            return {
                "url": url,
                "video_id": video_id,
                "success": True,
                "content": _format_plain_text(result["segments"]),
                "language": result["language_used"],
            }

    tasks = [fetch_one(url) for url in request.urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    output: List[Dict[str, Any]] = []
    for i, r in enumerate(results):
        if isinstance(r, Exception):
            output.append({"url": request.urls[i], "success": False, "error": str(r)})
        else:
            output.append(r)

    successful = sum(1 for r in output if r.get("success", False))

    return {
        "total": len(output),
        "successful": successful,
        "failed": len(output) - successful,
        "results": output,
    }


@app.post("/search")
async def search_content(request: SearchRequest) -> Dict[str, Any]:
    if not request.query:
        raise HTTPException(status_code=400, detail="No query provided")

    index = SearchIndex()
    index.clear()

    batch_request = BatchRequest(urls=request.urls, languages=request.languages)
    batch_result = await batch_transcripts(batch_request)

    for result in batch_result["results"]:
        if result.get("success"):
            text = result.get("content", "")
            doc_id = result.get("video_id", result.get("url"))
            index.build_index(doc_id, text)

    search_result = index.search(request.query)

    matches: List[Dict[str, Any]] = []
    doc_contents: Dict[str, str] = {
        r.get("video_id", r.get("url")): r.get("content", "")
        for r in batch_result["results"]
        if r.get("success")
    }

    for doc_id in search_result["doc_ids"]:
        content = doc_contents.get(doc_id, "")
        positions = search_result["positions"].get(doc_id, [])

        for pos in positions:
            start = max(0, pos - 40)
            end = min(len(content), pos + len(request.query) + 40)
            context = content[start:end]

            matches.append({
                "document_id": doc_id,
                "position": pos,
                "context": f"...{context}...",
            })

    return {
        "query": request.query,
        "matches": len(matches),
        "documents_with_matches": len(search_result["doc_ids"]),
        "results": matches,
    }


@app.get("/health")
async def health() -> Dict[str, Any]:
    cache_stats = _TRANSCRIPT_CACHE.stats()

    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "cache": cache_stats,
        "config": {
            "cache_size": CONFIG.cache_size,
            "max_concurrent": CONFIG.max_concurrent,
            "retry_attempts": CONFIG.retry_attempts,
        }
    }


if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    host = os.getenv("HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port, workers=1)
