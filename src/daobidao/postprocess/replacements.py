"""User-defined custom replacement dictionary (``wrong => right``)."""

from __future__ import annotations

import re

_SPLIT_RE = re.compile(r"\s*(?:=>|->|=)\s*")


def _is_ascii_only(s: str) -> bool:
    return bool(s) and all(ord(c) < 128 for c in s)


def apply_replacements(text: str, rules: dict[str, str]) -> str:
    """Apply longest-key-first replacement rules to ``text``.

    ASCII-only keys match case-insensitively on ASCII word boundaries so
    replacing ``js`` will not corrupt ``json``; CJK or mixed keys match
    literally.
    """
    if not text or not rules:
        return text

    clean_rules = {str(k): str(v) for k, v in rules.items() if str(k).strip()}
    if not clean_rules:
        return text

    # Build one combined alternation regex (longest first) so earlier
    # replacements cannot be re-matched by later rules.
    ordered_keys = sorted(clean_rules, key=len, reverse=True)
    lookup_lower = {k.lower(): v for k, v in clean_rules.items()}
    patterns: list[str] = []
    for k in ordered_keys:
        esc = re.escape(k)
        if _is_ascii_only(k) and k[0].isalnum() and k[-1].isalnum():
            patterns.append(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])")
        else:
            patterns.append(esc)

    combined = re.compile("|".join(patterns), re.IGNORECASE)

    def _sub(m: re.Match[str]) -> str:
        matched = m.group(0)
        if matched in clean_rules:
            return clean_rules[matched]
        if _is_ascii_only(matched):
            return lookup_lower.get(matched.lower(), matched)
        return matched

    return combined.sub(_sub, text)


def parse_replacements_text(raw: str) -> dict[str, str]:
    """Parse UI textarea lines (``wrong => right`` / ``->`` / ``=``) into dict.

    Ignores blank lines and lines starting with ``#``.
    """
    rules: dict[str, str] = {}
    if not raw:
        return rules
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = _SPLIT_RE.split(stripped, maxsplit=1)
        if len(parts) != 2:
            continue
        src, dst = parts[0].strip(), parts[1].strip()
        if src:
            rules[src] = dst
    return rules


def format_replacements_text(rules: dict[str, str]) -> str:
    """Serialize replacement dict to textarea lines (``wrong => right``)."""
    if not rules:
        return ""
    return "\n".join(f"{k} => {v}" for k, v in rules.items())


def ends_with_replacement_prefix(
    text: str, rules: dict[str, str] | tuple[str, ...] | list[str]
) -> bool:
    """Return True if ``text`` ends with a proper prefix of any rule key.

    Used during streaming holdback to avoid splitting a user replacement term
    across two committed deltas.
    """
    if not text or not rules:
        return False
    keys = rules.keys() if isinstance(rules, dict) else rules
    tail_lower = text.lower()
    for key in keys:
        k = str(key)
        if len(k) < 2:
            continue
        k_lower = k.lower()
        max_len = min(len(k_lower) - 1, len(tail_lower))
        for n in range(1, max_len + 1):
            if tail_lower.endswith(k_lower[:n]):
                return True
    return False
