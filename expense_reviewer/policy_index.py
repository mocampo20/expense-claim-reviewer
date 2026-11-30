"""Policy articles EX-200 to EX-206: loading and keyword search (read-only).

Article ids map to this loaded index, never to a path. The policy engine does not
use this module: its rules are written in Python.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

from .config import Paths
from .models import PolicyRef
from .storage import CorruptFile, StorageError

ARTICLE_IDS: tuple[str, ...] = get_args(PolicyRef)

MAX_QUERY_LENGTH = 200
MAX_RESULTS = 4
_SNIPPET_LENGTH = 200

_ID_LINE = re.compile(r"^\*\*Article ID:\*\*\s*(\S+)\s*$", re.MULTILINE)
_TAG_LINE = re.compile(r"^\*\*Tags:\*\*\s*(.+?)\s*$", re.MULTILINE)
_WORD = re.compile(r"[a-z0-9]+")
_STOP_WORDS = frozenset(
    "a an and are as at be by can do does for from how i if in is it my of on or "
    "the this to what when which with".split()
)

# A match in a title or tag says more about an article than one in its body.
_TITLE_WEIGHT, _TAG_WEIGHT, _HEADING_WEIGHT, _BODY_WEIGHT = 8, 5, 3, 1


@dataclass(frozen=True)
class Article:
    article_id: str
    title: str
    tags: tuple[str, ...]
    text: str


@dataclass(frozen=True)
class SearchResult:
    article_id: str
    title: str
    tags: tuple[str, ...]
    snippet: str


def _words(text: str) -> set[str]:
    """Lower-case words with a plain plural ``s`` removed (receipts -> receipt)."""
    words = set()
    for word in _WORD.findall(text.casefold()):
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word not in _STOP_WORDS:
            words.add(word)
    return words


def _parse_article(path: Path) -> Article:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise StorageError(f"{path.name}: policy article cannot be read") from None
    title = next(
        (line[2:].strip() for line in text.splitlines() if line.startswith("# ")), ""
    )
    article_id = _ID_LINE.search(text)
    tags = _TAG_LINE.search(text)
    if not (title and article_id and tags):
        raise CorruptFile(f"{path.name}: missing title, article id or tags")
    return Article(
        article_id=article_id.group(1),
        title=title,
        tags=tuple(tag.strip() for tag in tags.group(1).split(",")),
        text=text,
    )


def _body_lines(article: Article) -> list[str]:
    return [
        line.strip()
        for line in article.text.splitlines()
        if line.strip() and not line.startswith(("#", "**Article ID", "**Tags"))
    ]


def _snippet(article: Article, wanted: set[str]) -> str:
    """The body line that shares the most words with the query."""
    best = max(
        _body_lines(article),
        key=lambda line: len(wanted & _words(line)),
        default="",
    )
    if len(best) > _SNIPPET_LENGTH:
        return best[: _SNIPPET_LENGTH - 3] + "..."
    return best


def _score(article: Article, wanted: set[str]) -> int:
    headings = " ".join(
        line for line in article.text.splitlines() if line.startswith("##")
    )
    weighted = (
        (_TITLE_WEIGHT, article.title),
        (_TAG_WEIGHT, " ".join(article.tags)),
        (_HEADING_WEIGHT, headings),
        (_BODY_WEIGHT, " ".join(_body_lines(article))),
    )
    return sum(weight * len(wanted & _words(text)) for weight, text in weighted)


class PolicyIndex:
    def __init__(self, articles: dict[str, Article]) -> None:
        self._articles = articles

    @property
    def articles(self) -> tuple[Article, ...]:
        return tuple(self._articles[key] for key in sorted(self._articles))

    def get(self, article_id: str) -> Article:
        """Return one whole article. Raises KeyError for an unknown id."""
        return self._articles[article_id]

    def search(self, query: str) -> list[SearchResult]:
        """Return up to four articles by keyword overlap, best first.

        An empty list means nothing matched. Raises ValueError for a blank or
        overlong query.
        """
        if not query.strip() or len(query) > MAX_QUERY_LENGTH:
            raise ValueError(f"query must have 1 to {MAX_QUERY_LENGTH} characters")
        wanted = _words(query)
        scored = [(_score(article, wanted), article) for article in self.articles]
        ranked = sorted(
            (entry for entry in scored if entry[0]),
            key=lambda entry: (-entry[0], entry[1].article_id),
        )
        return [
            SearchResult(a.article_id, a.title, a.tags, _snippet(a, wanted))
            for _, a in ranked[:MAX_RESULTS]
        ]


def load_policy_index(paths: Paths) -> PolicyIndex:
    """Load the seven articles; a missing, extra or repeated id is refused."""
    try:
        files = [paths.policy_file, *sorted(paths.kb_dir.glob("*.md"))]
    except OSError:
        raise StorageError("policy articles cannot be listed") from None
    articles = [_parse_article(path) for path in files]
    if sorted(a.article_id for a in articles) != sorted(ARTICLE_IDS):
        raise CorruptFile("policy articles must be exactly EX-200 to EX-206")
    return PolicyIndex({article.article_id: article for article in articles})
