"""Auto-updating online tech-term casing dictionary with offline fallback.

Fetches curated open-source dictionaries (``huacnlee/autocorrect`` and
``made-in-common/case-police``) in a background daemon thread using jsDelivr
primary URLs with GitHub raw fallback, caches them locally, and merges them
with the built-in offline dictionary and user hotwords.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

import yaml

from daobidao.backends import IS_MACOS
from daobidao.logger import get_logger

logger = get_logger(__name__)

CASING_DICT_TTL_SECONDS = 7 * 24 * 3600.0

AUTOCORRECT_URLS: tuple[str, ...] = (
    "https://cdn.jsdelivr.net/gh/huacnlee/autocorrect@main/"
    ".autocorrectrc.template",
    "https://raw.githubusercontent.com/huacnlee/autocorrect/main/"
    ".autocorrectrc.template",
)

CASE_POLICE_FILES: tuple[str, ...] = (
    "abbreviates.json",
    "brands.json",
    "general.json",
    "products.json",
    "softwares.json",
)

CASE_POLICE_BASES: tuple[str, ...] = (
    "https://cdn.jsdelivr.net/gh/made-in-common/case-police@main/"
    "packages/case-police/dict",
    "https://raw.githubusercontent.com/made-in-common/case-police/main/"
    "packages/case-police/dict",
)

# Everyday English/French words or upstream typos that must not be auto-imported
# from online dictionaries.
_ONLINE_DENYLIST: frozenset[str] = frozenset(
    {
        "go",
        "it",
        "is",
        "in",
        "id",
        "c",
        "r",
        "pm",
        "am",
        "do",
        "or",
        "to",
        "by",
        "us",
        "uk",
        "no",
        "so",
        "up",
        "on",
        "at",
        "as",
        "if",
        "of",
        "we",
        "me",
        "he",
        "my",
        "be",
        "an",
        "vs",
        "hi",
        "ha",
        "less",
        "more",
        "make",
        "next",
        "edge",
        "echo",
        "box",
        "arc",
        "dash",
        "flow",
        "mint",
        "path",
        "play",
        "port",
        "post",
        "ring",
        "root",
        "sage",
        "salt",
        "seed",
        "self",
        "shell",
        "shift",
        "spark",
        "spring",
        "square",
        "stack",
        "stage",
        "star",
        "state",
        "steam",
        "storm",
        "stream",
        "stripe",
        "studio",
        "table",
        "target",
        "teams",
        "thread",
        "time",
        "toast",
        "token",
        "torch",
        "touch",
        "trace",
        "track",
        "train",
        "tree",
        "trend",
        "trust",
        "unity",
        "vault",
        "vector",
        "view",
        "vision",
        "voice",
        "watch",
        "wave",
        "wheel",
        "white",
        "wing",
        "wire",
        "wise",
        "word",
        "work",
        "world",
        "wrap",
        "write",
        "yield",
        "zero",
        "zone",
        "dos",
        "ont",
        "nvdia",
    }
)

_HOTWORD_SHORT_STOPWORDS: frozenset[str] = frozenset(
    {
        "is",
        "in",
        "it",
        "to",
        "of",
        "on",
        "at",
        "or",
        "by",
        "as",
        "if",
        "an",
        "be",
        "do",
        "no",
        "so",
        "up",
        "we",
        "me",
        "he",
        "my",
        "us",
    }
)

_CONTROL_CHARS = ("\n", "\r", "\t")


def get_casing_cache_path() -> Path:
    """Return platform-appropriate cache file path for online casing terms."""
    if IS_MACOS:
        return (
            Path(os.path.expanduser("~/Library/Caches/Daobidao"))
            / "casing_dict.json"
        )
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = (
        Path(xdg_cache) if xdg_cache else Path(os.path.expanduser("~/.cache"))
    )
    return base / "daobidao" / "casing_dict.json"


def _has_control_chars(value: str) -> bool:
    return any(ch in value for ch in _CONTROL_CHARS)


def parse_autocorrect_yaml(text: str) -> dict[str, str]:
    """Parse ``spellcheck.words`` from an autocorrect YAML template."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    if not isinstance(data, dict):
        return {}
    spellcheck = data.get("spellcheck")
    if not isinstance(spellcheck, dict):
        return {}
    words = spellcheck.get("words")
    if not isinstance(words, list):
        return {}

    out: dict[str, str] = {}
    for entry in words:
        if not isinstance(entry, str):
            continue
        cleaned = entry.strip()
        if not cleaned:
            continue
        if "=" in cleaned:
            wrong, right = cleaned.split("=", 1)
            wrong_clean = wrong.strip().lower()
            right_clean = right.strip()
            if wrong_clean and right_clean:
                out[wrong_clean] = right_clean
                out[right_clean.lower()] = right_clean
        else:
            out[cleaned.lower()] = cleaned
    return out


def parse_case_police_json(text: str) -> dict[str, str]:
    """Parse a case-police JSON dictionary mapping lowercase to canonical."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}

    out: dict[str, str] = {}
    for key, val in data.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        k = key.strip().lower()
        v = val.strip()
        if k and v:
            out[k] = v
    return out


def filter_safe_online_terms(raw: Mapping[str, str]) -> dict[str, str]:
    """Filter online terms to avoid corrupting normal prose or control chars."""
    out: dict[str, str] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        k = key.strip().lower()
        v = val.strip()
        if not (3 <= len(k) <= 48 and 1 <= len(v) <= 64):
            continue
        if not k.isascii() or _has_control_chars(k) or _has_control_chars(v):
            continue
        if not any(ch.isascii() and ch.isalpha() for ch in k):
            continue
        if k in _ONLINE_DENYLIST:
            continue
        out[k] = v
    return out


def extract_hotword_casing(hotwords: Iterable[str]) -> dict[str, str]:
    """Extract canonical casing entries from ASCII user hotwords."""
    out: dict[str, str] = {}
    for raw in hotwords:
        hw = str(raw).strip()
        if not (2 <= len(hw) <= 48):
            continue
        if not hw.isascii() or _has_control_chars(hw):
            continue
        if not any(ch.isascii() and ch.isalpha() for ch in hw):
            continue
        if len(hw) == 2 and hw.islower() and hw in _HOTWORD_SHORT_STOPWORDS:
            continue
        out[hw.lower()] = hw
    return out


def _download_text(urls: Iterable[str], timeout: float) -> str | None:
    """Fetch UTF-8 text from the first reachable URL; return None on failure."""
    for url in urls:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "daobidao"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    continue
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            e.close()
            logger.debug("casing_dict_url_failed", url=url, error=str(e))
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            ValueError,
        ) as e:
            logger.debug("casing_dict_url_failed", url=url, error=str(e))
    return None


def fetch_online_casing_terms(
    timeout: float = 5.0,
) -> tuple[dict[str, str], list[str]]:
    """Fetch online dictionaries and return ``(filtered_terms, sources)``.

    ``autocorrect`` is applied first and ``case-police`` second so that
    ``case-police`` canonical forms (e.g. ``Vim``) override ``autocorrect``
    variants (e.g. ``VIM``). Never raises.
    """
    merged: dict[str, str] = {}
    sources: list[str] = []

    ac_text = _download_text(AUTOCORRECT_URLS, timeout=timeout)
    if ac_text:
        ac_terms = parse_autocorrect_yaml(ac_text)
        if ac_terms:
            merged.update(ac_terms)
            sources.append("autocorrect")

    for filename in CASE_POLICE_FILES:
        urls = tuple(f"{base}/{filename}" for base in CASE_POLICE_BASES)
        cp_text = _download_text(urls, timeout=timeout)
        if not cp_text:
            continue
        cp_terms = parse_case_police_json(cp_text)
        if cp_terms:
            merged.update(cp_terms)
            sources.append(f"case-police:{filename}")

    return filter_safe_online_terms(merged), sources


CasingFetcher = Callable[[], tuple[dict[str, str], list[str]]]


class CasingDictManager:
    """Thread-safe stale-while-revalidate manager for online casing terms."""

    def __init__(
        self,
        cache_path: Path | None = None,
        *,
        ttl_seconds: float = CASING_DICT_TTL_SECONDS,
        fetcher: CasingFetcher | None = None,
    ):
        self._cache_path = cache_path
        self._ttl_seconds = ttl_seconds
        self._fetcher = fetcher
        self._lock = threading.Lock()
        self._online_terms: dict[str, str] = {}
        self._updated_at: float | None = None
        self._sources: list[str] = []
        self._updating = False
        self._error: str | None = None
        self._version = 0
        self._load_cache()

    def _resolved_cache_path(self) -> Path:
        if self._cache_path is not None:
            return self._cache_path
        return get_casing_cache_path()

    def _load_cache(self) -> None:
        path = self._resolved_cache_path()
        if not path.is_file():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(
                "casing_dict_cache_read_failed", path=str(path), error=str(exc)
            )
            return
        if not isinstance(payload, dict):
            return
        raw_terms = payload.get("terms")
        if not isinstance(raw_terms, dict):
            return
        terms = filter_safe_online_terms(raw_terms)
        updated_at = payload.get("updated_at")
        raw_sources = payload.get("sources")
        sources = (
            [str(s) for s in raw_sources if isinstance(s, str)]
            if isinstance(raw_sources, list)
            else []
        )
        ts = float(updated_at) if isinstance(updated_at, (int, float)) else None
        with self._lock:
            self._online_terms = terms
            self._updated_at = ts
            self._sources = sources
            if terms:
                self._version += 1

    def _save_cache(
        self,
        terms: dict[str, str],
        sources: list[str],
        updated_at: float,
    ) -> None:
        path = self._resolved_cache_path()
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": updated_at,
                "sources": sources,
                "terms": terms,
            }
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                json.dump(payload, tmp_file, ensure_ascii=False, sort_keys=True)
            os.replace(tmp_path, path)
            tmp_path = None
        except OSError as exc:
            logger.warning(
                "casing_dict_cache_write_failed",
                path=str(path),
                error=str(exc),
            )
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def is_stale(self) -> bool:
        with self._lock:
            if self._updated_at is None:
                return True
            return (time.time() - self._updated_at) > self._ttl_seconds

    def trigger_async(self) -> bool:
        """Start background dictionary refresh; skip if already updating."""
        with self._lock:
            if self._updating:
                return False
            self._updating = True
            self._error = None
        t = threading.Thread(
            target=self._run_sync,
            daemon=True,
            name="casing-dict-sync",
        )
        t.start()
        return True

    def trigger_if_stale(self) -> bool:
        """Trigger refresh only when cache is stale and no sync is running."""
        with self._lock:
            if self._updating:
                return False
            if (
                self._updated_at is not None
                and (time.time() - self._updated_at) <= self._ttl_seconds
            ):
                return False
            self._updating = True
            self._error = None
        t = threading.Thread(
            target=self._run_sync,
            daemon=True,
            name="casing-dict-sync",
        )
        t.start()
        return True

    def _run_sync(self) -> None:
        fetcher = self._fetcher or fetch_online_casing_terms
        try:
            terms, sources = fetcher()
            if not isinstance(terms, Mapping) or not isinstance(
                sources, (list, tuple)
            ):
                raise TypeError("fetcher must return (Mapping, list[str])")
            filtered = filter_safe_online_terms(terms)
            source_list = [str(s) for s in sources]
            with self._lock:
                existing_source_count = len(self._sources)
                has_existing = bool(self._online_terms)
            if not filtered:
                with self._lock:
                    self._error = "Failed to fetch online casing dictionary"
                logger.warning("casing_dict_sync_empty")
                return
            if (
                has_existing
                and existing_source_count > 0
                and len(source_list) < existing_source_count
            ):
                with self._lock:
                    self._error = (
                        f"Incomplete casing dictionary sync "
                        f"({len(source_list)}/{existing_source_count} sources)"
                    )
                logger.warning(
                    "casing_dict_sync_partial",
                    fetched_sources=len(source_list),
                    existing_sources=existing_source_count,
                )
                return
            now = time.time()
            self._save_cache(filtered, source_list, now)
            with self._lock:
                self._online_terms = filtered
                self._sources = source_list
                self._updated_at = now
                self._version += 1
                self._error = None
            logger.info(
                "casing_dict_sync_done",
                count=len(filtered),
                sources=len(source_list),
            )
        except Exception as exc:
            logger.warning("casing_dict_sync_failed", error=repr(exc))
            with self._lock:
                self._error = str(exc) or repr(exc)
        finally:
            with self._lock:
                self._updating = False

    def build_casing_map(
        self,
        builtin: Mapping[str, str],
        *,
        hotwords: Iterable[str] = (),
        include_online: bool = True,
    ) -> dict[str, str]:
        """Merge casing layers: online < builtin < user hotwords."""
        merged: dict[str, str] = {}
        if include_online:
            with self._lock:
                merged.update(self._online_terms)
        merged.update(builtin)
        merged.update(extract_hotword_casing(hotwords))
        return merged

    def snapshot(self, *, builtin_count: int | None = None) -> dict:
        """Return a thread-safe status snapshot for API / UI consumption."""
        from daobidao.postprocess.text_formatter import _CANONICAL_CASING

        builtin_keys = _CANONICAL_CASING.keys()
        b_count = len(builtin_keys) if builtin_count is None else builtin_count
        with self._lock:
            total_keys = set(builtin_keys) | set(self._online_terms.keys())
            return {
                "builtin_count": b_count,
                "online_count": len(self._online_terms),
                "total_count": len(total_keys),
                "updated_at": self._updated_at,
                "updating": self._updating,
                "error": self._error,
                "sources": list(self._sources),
            }
