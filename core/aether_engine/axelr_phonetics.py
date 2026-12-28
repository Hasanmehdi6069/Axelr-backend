# axelr_phonetics.py
"""Phonetic algorithms for Axelr: Soundex + Metaphone-lite + ensemble.

Kept separate: zero dependencies, single source for the JS port.
Merging it into the pipeline would couple the JS port to ONNX/VAD.

Honest scope: English-oriented, simplified Metaphone (NOT Double
Metaphone: no alternate codes, 4-char truncated). It will not
phonetically match Hindi/other scripts; specialist handling must
live elsewhere, not be claimed here.
"""
from __future__ import annotations

import re
from typing import Dict, Tuple

PHONEME_GRAPHEME_MAP: Dict[str, str] = {
    "ah": "a", "eh": "e", "ih": "i", "oh": "o", "uh": "u",
    "ae": "ai", "ee": "ea", "ie": "ei", "oo": "ou",
    "ck": "c", "ks": "x", "kw": "qu",
    "sh": "ti", "zh": "si", "ksh": "ction", "shun": "tion",
}
# Longest-first, single pass. The old sequential str.replace chain
# rewrote "sh" before "shun"/"ksh" could ever match (dead rules)
# and cascaded replacements into each other.
_NORMALIZE_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(PHONEME_GRAPHEME_MAP, key=len, reverse=True)))


class PhonemeGraphemeNormalizer:
    __slots__ = ("_map",)

    def __init__(self) -> None:
        self._map = PHONEME_GRAPHEME_MAP

    def normalize(self, text: str) -> str:
        return _NORMALIZE_RE.sub(lambda m: self._map[m.group(0)], text.lower())


_SOUNDEX_CODES = str.maketrans({
    **dict.fromkeys("bfpv", "1"), **dict.fromkeys("cgjkqsxz", "2"),
    **dict.fromkeys("dt", "3"), "l": "4",
    **dict.fromkeys("mn", "5"), "r": "6",
})


def soundex(word: str) -> str:
    """American Soundex. H/W do not break adjacency; vowels do."""
    letters = [c for c in word.lower() if "a" <= c <= "z"]
    if not letters:
        return ""
    first = letters[0].upper()
    prev = letters[0].translate(_SOUNDEX_CODES)
    prev = prev if prev.isdigit() else ""
    digits = []
    for ch in letters[1:]:
        if ch in "hw":
            continue
        code = ch.translate(_SOUNDEX_CODES)
        if not code.isdigit():       # vowel: breaks adjacency
            prev = ""
            continue
        if code != prev:
            digits.append(code)
        prev = code
        if len(digits) == 3:
            break
    return (first + "".join(digits) + "000")[:4]


def metaphone(word: str) -> str:
    """Simplified Metaphone, 4-char code. See module docstring."""
    letters = "".join(c for c in word.lower() if "a" <= c <= "z")
    if not letters:
        return ""
    w, n, i, out = letters, len(letters), 0, []
    # Silent-letter onsets: kn/gn/ps/wr -> second letter sounds;
    # wh -> w, rh -> r (old code produced ht00 / hm00 for what/rhyme).
    if w.startswith(("kn", "gn", "ps", "wr")):
        i = 1
    elif w.startswith("wh"):
        out.append("w")
        i = 2
    elif w.startswith("rh"):
        out.append("r")
        i = 2
    while i < n and len(out) < 4:
        ch, nxt = w[i], w[i + 1] if i + 1 < n else ""
        pair = ch + nxt
        if pair in ("ei", "ie"):
            out.append("i"); i += 2
        elif ch in "aeiou":
            if i == 0:
                out.append(ch)
            i += 1
        elif pair == "ch" or pair == "sh":
            out.append("x"); i += 2
        elif ch == "c" and nxt in "iey":
            out.append("s"); i += 2
        elif pair == "dg":
            out.append("j"); i += 2
        elif pair == "gh":
            out.append("k"); i += 2
        elif pair == "ph":
            out.append("f"); i += 2
        elif pair == "th":
            out.append("0"); i += 2
        elif ch == "h":
            if i == 0 or w[i - 1] not in "aeiou":
                out.append("h")
            i += 1
        elif ch == "w":
            if nxt in "aeiou":
                out.append("w")
            i += 1
        elif ch == "y":
            if nxt in "aeiou":
                out.append("y")
            i += 1
        elif ch == "x":
            out.append("ks"[: 4 - len(out)]); i += 1
        else:
            out.append({"b": "b", "c": "k", "d": "t", "f": "f", "g": "g",
                        "j": "j", "k": "k", "l": "l", "m": "m", "n": "n",
                        "p": "p", "q": "k", "r": "r", "s": "s", "t": "t",
                        "v": "f", "z": "s"}.get(ch, ""))
            i += 1
    code = "".join(out)[:4]
    return code + "0" * (4 - len(code))


metaphone_lite = metaphone  # honest name; metaphone kept for compat


class PhoneticEnsemble:
    """Coarse exact-code comparison: 0.0 / 0.5 / 1.0 only.
    Not a graded similarity; do not threshold it as one."""

    __slots__ = ()

    @staticmethod
    def encode(word: str) -> Tuple[str, str]:
        return soundex(word), metaphone(word)

    @staticmethod
    def compare(a: str, b: str) -> float:
        s1, m1 = PhoneticEnsemble.encode(a)
        s2, m2 = PhoneticEnsemble.encode(b)
        if not s1 or not s2:
            return 0.0
        return 0.5 * (s1 == s2) + 0.5 * (m1 == m2)


__all__ = ["PhonemeGraphemeNormalizer", "soundex", "metaphone",
           "metaphone_lite", "PhoneticEnsemble", "PHONEME_GRAPHEME_MAP"]
