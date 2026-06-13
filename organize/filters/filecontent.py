import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Callable, ClassVar, Dict, Literal, Union

from pydantic.config import ConfigDict
from pydantic.dataclasses import dataclass

from organize.filter import FilterConfig
from organize.logger import logger
from organize.output import Output
from organize.resource import Resource
from organize.utils import has_executable


PdfExtractor = Literal["auto", "pdftotext", "pdfminer"]


def _compress_chars(inp: str) -> str:
    # Compress lines consisting only of separated chars ("H e l l o  W o r l d")
    result = []
    for line in inp.splitlines():
        if re.match(r"^(\S +)+\S$", line):
            result.append(re.sub(r"(\S) ", repl=r"\g<1>", string=line))
        else:
            result.append(line)
    return "\n".join(result)


def _remove_nls(inp: str) -> str:
    # remove superfluous newlines
    return re.sub(pattern=r"\n{3,}", repl="\n\n", string=inp, flags=re.MULTILINE)


def clean(inp: str) -> str:
    return _remove_nls(_compress_chars(inp))


def extract_txt(
    path: Path,
    keep_layout: bool = True,
    pdf_extractor: "PdfExtractor" = "auto",
) -> str:
    return path.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _pdftotext_available() -> bool:
    # check whether the given path is executable
    ok = has_executable(name="pdftotext")
    if not ok:
        logger.warning("pdftotext not available. Falling back to pdfminer library.")
    return ok


def _extract_with_pdftotext(path: Path, keep_layout: bool) -> str:
    if keep_layout:
        args = ["-layout", str(path), "-"]
    else:
        args = [str(path), "-"]
    result = subprocess.check_output(
        ("pdftotext", *args),
        text=True,
        stderr=subprocess.DEVNULL,
    )
    return clean(result)


def _extract_with_pdfminer(path: Path) -> str:
    from pdfminer import high_level

    return clean(high_level.extract_text(path))


def extract_pdf(
    path: Path,
    keep_layout: bool = True,
    pdf_extractor: PdfExtractor = "auto",
) -> str:
    """Extract text from a PDF.

    `pdf_extractor` selects the backend:
      - `"auto"` (default): use `pdftotext` when available, else `pdfminer`.
        Preserves the historical behaviour.
      - `"pdftotext"`: force `pdftotext`. Honours `keep_layout`.
      - `"pdfminer"`: force `pdfminer`. `keep_layout` has no effect.

    Useful when rules are authored against the reading-order text that
    `pdfminer` produces — `pdftotext` (with or without `-layout`) reorders
    multi-line content differently and may break those regexes.
    """
    if pdf_extractor == "pdfminer":
        return _extract_with_pdfminer(path=path)
    if pdf_extractor == "pdftotext":
        return _extract_with_pdftotext(path=path, keep_layout=keep_layout)
    # auto
    if _pdftotext_available():
        return _extract_with_pdftotext(path=path, keep_layout=keep_layout)
    return _extract_with_pdfminer(path=path)


def extract_docx(
    path: Path,
    keep_layout: bool = True,
    pdf_extractor: PdfExtractor = "auto",
) -> str:
    import docx2txt  # type: ignore

    result = docx2txt.process(path)
    return clean(result)


EXTRACTORS: Dict[str, Callable[..., str]] = {
    ".md": extract_txt,
    ".txt": extract_txt,
    ".log": extract_txt,
    ".pdf": extract_pdf,
    ".docx": extract_docx,
}


@lru_cache(maxsize=4096)
def _cached_textract(
    path: Path,
    mtime: int,
    keep_layout: bool,
    pdf_extractor: PdfExtractor,
) -> str:
    """Backend text extraction, memoized on (path, mtime, options).

    `mtime` participates in the cache key so a file modified during a run is
    re-extracted rather than served stale. The cache is process-local, so it
    lives only for the duration of a single `organize` invocation — a fresh
    run starts empty. `maxsize` bounds memory for very large trees while still
    collapsing the common case (one file referenced by many rules) to a single
    extraction.
    """
    extractor = EXTRACTORS[path.suffix.lower()]
    return extractor(path, keep_layout=keep_layout, pdf_extractor=pdf_extractor)


def textract(
    path: Path,
    keep_layout: bool = True,
    pdf_extractor: PdfExtractor = "auto",
) -> str:
    """Extract text from a file, caching the result for the process lifetime.

    `FileContent.matches()` calls this once per filter evaluation, so without
    caching a document is re-extracted once for every `filecontent` filter
    across every rule. Caching by (path, mtime, keep_layout, pdf_extractor)
    collapses that to a single extraction per (file, options) pair per run.
    """
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        # Missing/unreadable: don't cache; let the extractor raise as before.
        extractor = EXTRACTORS[path.suffix.lower()]
        return extractor(path, keep_layout=keep_layout, pdf_extractor=pdf_extractor)
    return _cached_textract(path, mtime, keep_layout, pdf_extractor)


@dataclass(config=ConfigDict(coerce_numbers_to_str=True, extra="forbid"))
class FileContent:
    """Matches file content with the given regular expression.

    Supports .md, .txt, .log, .pdf and .docx files.

    For PDF content extraction poppler should be installed for the `pdftotext` command.
    If this is not available `filecontent` will fall back to the `pdfminer` library.

    Attributes:
        expr (str): The regular expression to be matched.
        keep_layout (bool): Whether to preserve the visual layout when extracting
            text from PDFs via `pdftotext`. Defaults to `True`, which uses
            `pdftotext -layout` so multi-column documents keep their column
            structure. Set to `False` for `pdftotext`'s flow-ordered output.
            Ignored for non-PDF formats and when `pdf_extractor="pdfminer"`.
        pdf_extractor (str): Which PDF text extractor to use. One of
            `"auto"` (default — use `pdftotext` if available, else
            `pdfminer`), `"pdftotext"` (force `pdftotext`, requires poppler),
            or `"pdfminer"` (force the pure-Python `pdfminer` library).
            `pdfminer` produces reading-order text that is friendlier to
            regexes authored against the document's natural flow.
            Ignored for non-PDF formats.

    Any named groups (`(?P<groupname>.*)`) in your regular expression will
    be returned like this:

    **Returns:**

    - `{filecontent.groupname}`: The text matched with the named group
      `(?P<groupname>)`

    You can test the filter on any file by running:

    ```sh
    python -m organize.filters.filecontent "/path/to/file.pdf"
    ```
    """

    expr: str = r"(?P<all>.*)"
    keep_layout: bool = True
    pdf_extractor: PdfExtractor = "auto"

    filter_config: ClassVar[FilterConfig] = FilterConfig(
        name="filecontent",
        files=True,
        dirs=False,
    )

    def __post_init__(self):
        self._expr = re.compile(self.expr, re.MULTILINE | re.DOTALL)

    def matches(self, path: Path) -> Union[re.Match, None]:
        try:
            content = textract(
                path,
                keep_layout=self.keep_layout,
                pdf_extractor=self.pdf_extractor,
            )
            match = self._expr.search(content)
            return match
        except Exception:
            return None

    def pipeline(self, res: Resource, output: Output) -> bool:
        assert res.path is not None, "Does not support standalone mode"
        match = self.matches(path=res.path)

        if match:
            res.deep_merge(self.filter_config.name, match.groupdict())
        return bool(match)


if __name__ == "__main__":
    import sys

    print(textract(Path(sys.argv[1])))
