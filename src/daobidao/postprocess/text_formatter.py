"""Mixed CJK-Latin formatting, tech-term casing, punctuation, and fillers.

Pure Python, zero external dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# Curated unambiguous tech / brand / platform / acronym canonical casings.
# Deliberately excludes ambiguous short words like go/it/is/in/pm/am/c/r/id.
_CANONICAL_CASING: dict[str, str] = {
    # Apple & desktop platforms
    "macos": "macOS",
    "ios": "iOS",
    "ipados": "iPadOS",
    "iphone": "iPhone",
    "ipad": "iPad",
    "macbook": "MacBook",
    "imac": "iMac",
    "airpods": "AirPods",
    "homebrew": "Homebrew",
    "linux": "Linux",
    "ubuntu": "Ubuntu",
    "debian": "Debian",
    "windows": "Windows",
    "android": "Android",
    # Dev & cloud platforms
    "github": "GitHub",
    "gitlab": "GitLab",
    "wechat": "WeChat",
    "chatgpt": "ChatGPT",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "claude": "Claude",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "cursor": "Cursor",
    "docker": "Docker",
    "dockerfile": "Dockerfile",
    "kubernetes": "Kubernetes",
    "chrome": "Chrome",
    "safari": "Safari",
    "firefox": "Firefox",
    "vscode": "VS Code",
    "vs code": "VS Code",
    "jetbrains": "JetBrains",
    "notion": "Notion",
    "slack": "Slack",
    "figma": "Figma",
    "cloudflare": "Cloudflare",
    "vercel": "Vercel",
    "aws": "AWS",
    "gcp": "GCP",
    "azure": "Azure",
    "nvidia": "NVIDIA",
    "cuda": "CUDA",
    "coreml": "CoreML",
    "pypi": "PyPI",
    "huggingface": "HuggingFace",
    "modelscope": "ModelScope",
    # Languages & frameworks
    "python": "Python",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "java": "Java",
    "rust": "Rust",
    "swift": "Swift",
    "kotlin": "Kotlin",
    "react": "React",
    "vue": "Vue",
    "next.js": "Next.js",
    "nextjs": "Next.js",
    "node.js": "Node.js",
    "nodejs": "Node.js",
    "fastapi": "FastAPI",
    "django": "Django",
    "flask": "Flask",
    "pytorch": "PyTorch",
    "tensorflow": "TensorFlow",
    "numpy": "NumPy",
    "pandas": "Pandas",
    "onnx": "ONNX",
    "onnxruntime": "ONNX Runtime",
    "sqlite": "SQLite",
    "postgresql": "PostgreSQL",
    "mysql": "MySQL",
    "redis": "Redis",
    "mongodb": "MongoDB",
    "graphql": "GraphQL",
    "nginx": "Nginx",
    "git": "Git",
    "markdown": "Markdown",
    "oauth": "OAuth",
    "jwt": "JWT",
    "grpc": "gRPC",
    "wasm": "WASM",
    "webrtc": "WebRTC",
    "websocket": "WebSocket",
    "wifi": "Wi-Fi",
    "wi-fi": "Wi-Fi",
    "devops": "DevOps",
    # Common uppercase acronyms
    "api": "API",
    "sdk": "SDK",
    "cli": "CLI",
    "ui": "UI",
    "ux": "UX",
    "llm": "LLM",
    "ai": "AI",
    "asr": "ASR",
    "stt": "STT",
    "tts": "TTS",
    "itn": "ITN",
    "vad": "VAD",
    "cpu": "CPU",
    "gpu": "GPU",
    "ram": "RAM",
    "ssd": "SSD",
    "url": "URL",
    "uri": "URI",
    "http": "HTTP",
    "https": "HTTPS",
    "ssh": "SSH",
    "tcp": "TCP",
    "udp": "UDP",
    "dns": "DNS",
    "vpn": "VPN",
    "json": "JSON",
    "yaml": "YAML",
    "toml": "TOML",
    "xml": "XML",
    "html": "HTML",
    "css": "CSS",
    "sql": "SQL",
    "pr": "PR",
    "ci": "CI",
    "cd": "CD",
    "ide": "IDE",
    "os": "OS",
    "pdf": "PDF",
    "csv": "CSV",
    "png": "PNG",
    "jpg": "JPG",
    "wav": "WAV",
    "mp3": "MP3",
    "fps": "FPS",
    "kpi": "KPI",
    "okr": "OKR",
    "ppt": "PPT",
    "ceo": "CEO",
    "cto": "CTO",
    "qa": "QA",
    "sre": "SRE",
    "ok": "OK",
}


def compile_casing_pattern(keys: Iterable[str]) -> re.Pattern[str] | None:
    """Compile a case-insensitive boundary regex for canonical casing keys."""
    sorted_keys = sorted(
        {k.lower() for k in keys if k},
        key=len,
        reverse=True,
    )
    if not sorted_keys:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9_/.])("
        + "|".join(re.escape(k) for k in sorted_keys)
        + r")(?![A-Za-z0-9_/.:])",
        re.IGNORECASE,
    )


_CASING_RE = compile_casing_pattern(_CANONICAL_CASING)
assert _CASING_RE is not None

# CJK character range (Unified Ideographs)
_CJK = r"\u4e00-\u9fff"
_CJK_CHAR_RE = re.compile(rf"[{_CJK}]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")

# Tightly-bound Chinese numeric affixes (no space inserted between digit & affix)
_TIGHT_AFTER_DIGIT = (
    "小时|分钟|块钱|公里|公斤|厘米|毫米|平方|立方|号楼|号线|"
    "年|月|日|号|点|分|秒|时|刻|万|亿|千|百|十|元|块|毛|角|"
    "折|倍|成|级|档|层|楼|室|路|届|轮|期|季|集|版|代|款|名|"
    "位|个|条|项|章|节|页|行|列|题|步|次|遍|天|周|岁|斤|两|"
    "克|米|升|度|瓦|伏|安|核|帧|毫"
)
_TIGHT_BEFORE_DIGIT = "零下|版本|第|约|近|共|满|超|达|仅|负|正"
_TIGHT_BEFORE_RE = re.compile(rf"(?:\d[年月日点]|{_TIGHT_BEFORE_DIGIT})$")
_CJK_THEN_LATIN_RE = re.compile(rf"([{_CJK}])([A-Za-z])")
_LATIN_THEN_CJK_RE = re.compile(rf"([A-Za-z])([{_CJK}])")
_CJK_THEN_DIGIT_RE = re.compile(rf"([{_CJK}])(\d)")
_DIGIT_THEN_CJK_RE = re.compile(rf"(\d)([{_CJK}])")
_TIGHT_AFTER_RE = re.compile(rf"^(?:{_TIGHT_AFTER_DIGIT})")

# Full-width CJK punctuation
_CJK_PUNCT = "，。？！：；、（）【】《》"
_SPACE_BEFORE_CJK_PUNCT_RE = re.compile(rf" +(?=[{re.escape(_CJK_PUNCT)}])")
_SPACE_AFTER_CJK_PUNCT_RE = re.compile(rf"(?<=[{re.escape(_CJK_PUNCT)}]) +")
_DUP_PUNCT_RE = re.compile(r"([，。？！：；、,?!:;])\1+")

_EN_PUNCT_MAP = str.maketrans(
    {
        "，": ",",
        "。": ".",
        "？": "?",
        "！": "!",
        "：": ":",
        "；": ";",
        "、": ",",
        "（": "(",
        "）": ")",
    }
)
_EN_PUNCT_SPACE_RE = re.compile(r"([,?!;])(?=[A-Za-z0-9])")
_EN_COLON_SPACE_RE = re.compile(r"(?<!\d):(?!\d|//)(?=[A-Za-z])")
_EN_CJK_PERIOD_SPACE_RE = re.compile(r"。(?=[A-Za-z0-9])")
_EN_SENTENCE_START_RE = re.compile(r"(?:^|[.!?]\s+)([a-z])")

# Conservative oral filler cleanup (opt-in)
_LEADING_FILLER_RE = re.compile(
    r"^(?:就是说|然后呢|嗯|呃|额|啊|哦|那个)[，,、\s]+"
)
_TRIPLE_STUTTER_RE = re.compile(rf"([{_CJK}])\1{{2,}}")
_PRONOUN_STUTTER_RE = re.compile(
    r"(我|你|他|她|它|这|那)\1+(?=[想要是在有会能得])"
)


def _is_cjk_char(ch: str) -> bool:
    return bool(ch) and "\u4e00" <= ch <= "\u9fff"


def normalize_english_casing(
    text: str,
    *,
    casing_map: Mapping[str, str] | None = None,
    pattern: re.Pattern[str] | None = None,
) -> str:
    """Apply canonical casing to unambiguous tech/brand/acronym terms."""
    if not text:
        return text
    if casing_map is None:
        return _CASING_RE.sub(
            lambda m: _CANONICAL_CASING[m.group(1).lower()],
            text,
        )
    if not casing_map:
        return text
    active_pattern = (
        pattern
        if pattern is not None
        else compile_casing_pattern(casing_map.keys())
    )
    if active_pattern is None:
        return text
    return active_pattern.sub(
        lambda m: casing_map[m.group(1).lower()],
        text,
    )


def format_cjk_latin_spacing(text: str, *, prev_char: str = "") -> str:
    """Insert single spaces between CJK and Latin letters or standalone numbers.

    Tightly-bound Chinese numeric affixes (``2026年5月8号``, ``50万``,
    ``第12轮``, ``100块``, ``123毫秒``) remain unspaced for natural reading.
    When ``prev_char`` is supplied (streaming delta mode), also inserts a
    single leading space across the chunk boundary when needed.
    """
    if not text:
        return text

    out = _CJK_THEN_LATIN_RE.sub(r"\1 \2", text)
    out = _LATIN_THEN_CJK_RE.sub(r"\1 \2", out)

    def _space_cjk_digit(m: re.Match[str]) -> str:
        start = m.start(2)
        before = out[:start]
        if _TIGHT_BEFORE_RE.search(before):
            return m.group(0)
        return f"{m.group(1)} {m.group(2)}"

    out = _CJK_THEN_DIGIT_RE.sub(_space_cjk_digit, out)

    def _space_digit_cjk(m: re.Match[str]) -> str:
        after = out[m.start(2) :]
        if _TIGHT_AFTER_RE.match(after):
            return m.group(0)
        return f"{m.group(1)} {m.group(2)}"

    out = _DIGIT_THEN_CJK_RE.sub(_space_digit_cjk, out)

    # Boundary spacing with previously emitted streaming character
    if prev_char and not prev_char.isspace() and not out[0].isspace():
        p = prev_char[-1]
        c = out[0]
        if (
            (_is_cjk_char(p) and c.isascii() and c.isalpha())
            or (p.isascii() and p.isalpha() and _is_cjk_char(c))
            or (
                _is_cjk_char(p)
                and c.isascii()
                and c.isdigit()
                and not _TIGHT_BEFORE_RE.search(prev_char)
            )
            or (
                p.isascii()
                and p.isdigit()
                and _is_cjk_char(c)
                and not _TIGHT_AFTER_RE.match(out)
            )
        ):
            out = " " + out

    return out


def clean_mixed_punctuation(
    text: str, *, is_sentence_start: bool = True
) -> str:
    """Clean stray spaces around CJK punctuation and normalize pure English."""
    if not text:
        return text

    out = text
    has_cjk = bool(_CJK_CHAR_RE.search(out))
    has_ascii_alpha = bool(_ASCII_LETTER_RE.search(out))
    has_cjk_punct = any(ch in _CJK_PUNCT for ch in out)

    if has_ascii_alpha and not has_cjk:
        out = _EN_CJK_PERIOD_SPACE_RE.sub(". ", out)
        out = out.translate(_EN_PUNCT_MAP)
        out = _EN_PUNCT_SPACE_RE.sub(r"\1 ", out)
        out = _EN_COLON_SPACE_RE.sub(": ", out)
        out = re.sub(r" +([,.?!:;])", r"\1", out)
        # Capitalize sentence starts only for real sentences (multiple words
        # ending in sentence punctuation or converted from CJK punctuation),
        # so bare fragments like "hello" / "final" stay untouched.
        if is_sentence_start and (
            has_cjk_punct
            or (len(out.split()) >= 2 and out.endswith((".", "?", "!")))
        ):

            def _cap_sentence(m: re.Match[str]) -> str:
                idx = m.start(1)
                word_match = re.match(r"[A-Za-z]+", out[idx:])
                if word_match and any(
                    ch.isupper() for ch in word_match.group(0)[1:]
                ):
                    return m.group(0)
                return m.group(0)[:-1] + m.group(1).upper()

            out = _EN_SENTENCE_START_RE.sub(_cap_sentence, out)
    else:
        out = _SPACE_BEFORE_CJK_PUNCT_RE.sub("", out)
        out = _SPACE_AFTER_CJK_PUNCT_RE.sub("", out)

    out = _DUP_PUNCT_RE.sub(r"\1", out)
    return out


def remove_oral_fillers(text: str) -> str:
    """Conservatively remove leading filler interjections and obvious stutters.

    Preserves legitimate two-character reduplications (``慢慢``, ``看看``, ``谢谢``).
    """
    if not text:
        return text
    out = _LEADING_FILLER_RE.sub("", text)
    out = _TRIPLE_STUTTER_RE.sub(r"\1", out)
    out = _PRONOUN_STUTTER_RE.sub(r"\1", out)
    return out
