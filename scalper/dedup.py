"""Cross-source duplicate detection. The same story usually appears on several feeds within
seconds to minutes; only the first copy is classified and traded, and the report uses the
duplicates to measure which source is fastest."""
from __future__ import annotations

import re
from collections import deque

# Boilerplate datelines that differ between feeds for the same story.
_PREFIXES = [
    r"^金十数据\d{1,2}月\d{1,2}日讯[，,]?",
    r"^财联社\d{1,2}月\d{1,2}日电[，,]?",
    r"^Odaily星球日报讯",
    r"^Foresight News 消息[，,]?",
    r"^PANews \d{1,2}月\d{1,2}日消息[，,]?",
    r"^据[^，,]{1,15}(报道|消息)[，,]",
    r"^(新华社|央视新闻|格隆汇|智通财经)\d{0,2}月?\d{0,2}日?(电|讯)?[，,]?",
]
_PREFIX_RE = re.compile("|".join(_PREFIXES))
_KEEP_RE = re.compile(r"[^0-9a-z一-鿿]+")


def normalize(headline: str) -> str:
    text = headline.strip()
    text = _PREFIX_RE.sub("", text)
    return _KEEP_RE.sub("", text.lower())


def bigrams(text: str) -> frozenset[str]:
    return frozenset(text[i : i + 2] for i in range(len(text) - 1))


def overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Overlap coefficient |A∩B| / min(|A|,|B|) - robust to one headline being longer."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


class Deduper:
    def __init__(self, window_s: float = 3600.0, threshold: float = 0.7, min_bigrams: int = 8):
        self.window_s = window_s
        self.threshold = threshold
        self.min_bigrams = min_bigrams
        # (seen_at, uid, root uid of its story, source, bigrams)
        self._recent: deque[tuple[float, str, str, str, frozenset[str]]] = deque()

    def check(self, uid: str, source: str, headline: str, seen_at: float) -> str | None:
        """Return the uid of the first copy of this story (from another source), else None.
        Registers the item either way."""
        while self._recent and seen_at - self._recent[0][0] > self.window_s:
            self._recent.popleft()
        grams = bigrams(normalize(headline))
        root = None
        if len(grams) >= self.min_bigrams:
            for _, _other_uid, other_root, other_source, other_grams in self._recent:
                if other_source != source and overlap(grams, other_grams) >= self.threshold:
                    root = other_root
                    break
        self._recent.append((seen_at, uid, root or uid, source, grams))
        return root
