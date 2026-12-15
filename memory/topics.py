"""Local, read-only subject matching. Never used for writes or fact verification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

import yaml

from common.regions import region_data


@dataclass(frozen=True)
class Term:
    topic: str
    words: tuple[str, ...]
    heading: bool


def _load():
    spec = yaml.safe_load(files("memory").joinpath("synonyms.yaml").read_text("utf-8"))
    words: dict[str, Term] = {}
    types: dict[str, str] = {}
    for topic, entry in spec.items():
        for kind in entry["question_types"]:
            if kind in types:
                raise ValueError(f"Ambiguous question type: {kind}")
            types[kind] = topic
        for i, group in enumerate([entry["headings"], *entry["terms"]]):
            term = Term(topic, tuple(group), i == 0)
            for word in group:
                if word in words or not re.fullmatch(r"[^\W_]{2,20}", word):
                    raise ValueError(f"Invalid or ambiguous retrieval word: {word}")
                words[word] = term
    return words, types


_WORDS, _TYPES = _load()
# Match 换工作 before 工作 and 研究生考试 before 考试. Never recursively
# classify the expanded text, which would turn one subject into a whole topic.
_PATTERN = re.compile("(?=(" + "|".join(sorted(_WORDS, key=len, reverse=True)) + "))")


def _spans(text: str) -> list[tuple[int, int, str]]:
    """Resolve overlapping words once for both matching and normalization."""
    spans: list[tuple[int, int, str]] = []
    for match in _PATTERN.finditer(text):
        start, end = match.span(1)
        word = match[1]
        if spans and start < spans[-1][1]:
            # In 准备考研 the shared 考 belongs to the concrete subject.
            previous = spans[-1][2]
            if previous != "备考" and len(previous) >= len(word):
                continue
            spans.pop()
        spans.append((start, end, word))
    # A separate 备考 in 备考高考 must not become an alternative FTS
    # phrase that admits every other kind of exam.
    if ("备考" in text or "考试" in text) and any(
        word not in ("备考", "考试") and "考" in word for _, _, word in spans
    ):
        return [span for span in spans if span[2] not in ("备考", "考试")]
    return spans


@cache
def _cities() -> set[str]:
    return {
        node["name"].removesuffix("市")
        for node in region_data()["nodes"].values()
        if node["level"] == "city" and node["name"].endswith("市")
    }


def located_topic(text: str) -> str | None:
    """Keep a city immediately qualifying a subject even without a history verb."""
    for start, end, _ in _spans(text):
        prefix = text[:start].removesuffix("的").removesuffix("市")
        for size in range(min(8, len(prefix)), 1, -1):
            if prefix[-size:] in _cities():
                return text[len(prefix) - size : end]
    return None


def _terms(text: str) -> set[Term]:
    return {_WORDS[word] for _, _, word in _spans(text)}


def labels(text: str, question_type: str | None = None) -> set[str]:
    result = {term.topic for term in _terms(text)}
    if question_type in _TYPES:
        result.add(_TYPES[question_type])
    return result


def _normalize(text: str) -> str:
    # Preserve all qualifiers outside an alias, including names and locations.
    parts = []
    cursor = 0
    for start, end, word in _spans(text):
        parts.extend((text[cursor:start], "\0" + _WORDS[word].words[0] + "\0"))
        cursor = end
    return "".join(parts) + text[cursor:]


class TopicQuery:
    def __init__(self, query: str, explicit: str | None = None):
        self.explicit = explicit
        self.literal = _normalize(explicit) if explicit else ""
        self.terms = _terms(explicit or query)
        specific = {t.topic for t in self.terms if not t.heading}
        self.broad = {t.topic for t in self.terms if t.heading} - specific
        self.phrases = sorted(
            word for t in self.terms if not t.heading or t.topic in self.broad for word in t.words
        )

    def matches(
        self, text: str, *, question_type: str | None = None, topic: str | None = None
    ) -> bool:
        if self.explicit and self.explicit not in _WORDS:
            # A compound like “上海换工作” must not match “北京跳槽”.
            return self.explicit in text or self.literal in _normalize(text)
        if not self.terms:
            return False
        if topic in self.broad or (question_type and _TYPES.get(question_type) in self.broad):
            return True
        return any(
            term.topic in self.broad or (not term.heading and term in self.terms)
            for term in _terms(text)
        )
