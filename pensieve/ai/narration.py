"""Extract short, complete factual copy for the spoken editions."""

import re

MAX_CHAPTER_CHARS = 365
_COMMENTARY = re.compile(r"\bwhy (?:it|this) matters\b|\bwhy you should care\b", re.IGNORECASE)
_CITATION = re.compile(r"[ \t]*\[\d{1,2}(?:\s*,\s*\d{1,2})*\]")
_BOUNDARY = re.compile(r"""[.!?]+["'”’)]*(?=\s+|$)""")
_ABBREVIATION = re.compile(r"\b(?:(?:[A-Za-z]\.){2,}|Mr\.|Mrs\.|Ms\.|Dr\.|Prof\.|St\.)$", re.IGNORECASE)
_BAD_COPY = re.compile(r"https?://|www\.|\.{3}|…|\[\d", re.IGNORECASE)


def checked(text: str) -> bool:
    return (
        0 < len(text) <= MAX_CHAPTER_CHARS
        and any(char.isalpha() for char in text)
        and text.rstrip("\"'”’)").endswith((".", "!", "?"))
        and not (_COMMENTARY.search(text) or _BAD_COPY.search(text))
    )


def factual_script(summary: str, headline: str = "", *, include_headline: bool = False) -> str:
    """Use complete sentences from the factual summary, with the headline as a bounded fallback."""
    title = " ".join(_CITATION.sub("", _COMMENTARY.split(headline, maxsplit=1)[0]).split())
    if title and not title.rstrip("\"'”’)").endswith((".", "!", "?")):
        title += "."
    title = title if checked(title) else ""
    text = " ".join(_CITATION.sub("", _COMMENTARY.split(summary, maxsplit=1)[0]).split())
    sentences = [title] if include_headline and title else []
    start = 0
    for end in _BOUNDARY.finditer(text):
        sentence = text[start:end.end()].strip()
        if _ABBREVIATION.search(sentence) and end.end() < len(text):
            continue
        if not checked(sentence) or len(" ".join([*sentences, sentence])) > MAX_CHAPTER_CHARS:
            break
        if sentence.casefold() != title.casefold() or not sentences:
            sentences.append(sentence)
            if len(sentences) == 2:
                break
        start = end.end()
    return " ".join(sentences) or title
