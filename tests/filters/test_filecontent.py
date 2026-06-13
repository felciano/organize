from pathlib import Path

import pytest
from conftest import make_files, read_files

from organize import Config
from organize.filters import filecontent as filecontent_mod
from organize.filters.filecontent import FileContent


def test_filecontent(fs):
    # inspired by https://github.com/tfeldmann/organize/issues/43
    files = {
        "Test1.txt": "Lorem MegaCorp Ltd. ipsum\nInvoice 12345\nMore text\nID: 98765",
        "Test2.txt": "Tests",
        "Test3.txt": "My Homework ...",
    }
    make_files(files, "test")
    Config.from_string(
        r"""
        rules:
        - locations: "/test"
          filters:
            - filecontent: 'MegaCorp Ltd.+^Invoice (?P<number>\w+)$.+^ID: 98765$'
          actions:
            - rename: "MegaCorp_Invoice_{filecontent.number}.txt"
        - locations: "/test"
          filters:
            - filecontent: '.*Homework.*'
          actions:
            - rename: "Homework.txt"
        """
    ).execute(simulate=False)
    assert read_files("test") == {
        "Homework.txt": "My Homework ...",
        "MegaCorp_Invoice_12345.txt": "Lorem MegaCorp Ltd. ipsum\nInvoice 12345\nMore text\nID: 98765",
        "Test2.txt": "Tests",
    }


def test_filecontent_defaults_to_keep_layout():
    """The dataclass default preserves the historical pdftotext -layout behaviour."""
    assert FileContent().keep_layout is True


def test_filecontent_accepts_keep_layout_false():
    """The new option is wired through to the dataclass field."""
    assert FileContent(expr=".*", keep_layout=False).keep_layout is False


def test_filecontent_passes_keep_layout_to_pdftotext(tmp_path, monkeypatch):
    """When keep_layout=False, the pdftotext extractor must be called without -layout."""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = []

    def fake_extract(path: Path, keep_layout: bool) -> str:
        calls.append((path, keep_layout))
        return "Hello world"

    monkeypatch.setattr(filecontent_mod, "_pdftotext_available", lambda: True)
    monkeypatch.setattr(filecontent_mod, "_extract_with_pdftotext", fake_extract)

    layout = FileContent(expr=r"(?P<g>Hello)")
    assert layout.matches(pdf) is not None
    flow = FileContent(expr=r"(?P<g>Hello)", keep_layout=False)
    assert flow.matches(pdf) is not None

    assert calls == [(pdf, True), (pdf, False)]


def test_pdftotext_extractor_omits_layout_flag_when_false(tmp_path, monkeypatch):
    """Direct check on the args passed to the pdftotext binary."""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    captured = []

    def fake_check_output(cmd, **kwargs):
        captured.append(cmd)
        return ""

    monkeypatch.setattr(filecontent_mod.subprocess, "check_output", fake_check_output)

    filecontent_mod._extract_with_pdftotext(pdf, keep_layout=True)
    filecontent_mod._extract_with_pdftotext(pdf, keep_layout=False)

    assert captured[0] == ("pdftotext", "-layout", str(pdf), "-")
    assert captured[1] == ("pdftotext", str(pdf), "-")


# ---------------------------------------------------------------------------
# pdf_extractor option — explicit backend selection
# ---------------------------------------------------------------------------


def test_filecontent_pdf_extractor_defaults_to_auto():
    assert FileContent().pdf_extractor == "auto"


def test_pdf_extractor_pdfminer_bypasses_pdftotext(tmp_path, monkeypatch):
    """Setting `pdf_extractor: pdfminer` must skip pdftotext entirely,
    even when the binary is available."""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"pdftotext": 0, "pdfminer": 0}

    def fake_pdftotext(path, keep_layout):
        calls["pdftotext"] += 1
        return "from pdftotext"

    def fake_pdfminer(path):
        calls["pdfminer"] += 1
        return "from pdfminer"

    monkeypatch.setattr(filecontent_mod, "_pdftotext_available", lambda: True)
    monkeypatch.setattr(filecontent_mod, "_extract_with_pdftotext", fake_pdftotext)
    monkeypatch.setattr(filecontent_mod, "_extract_with_pdfminer", fake_pdfminer)

    fc = FileContent(expr=r"(?P<g>from\s+\w+)", pdf_extractor="pdfminer")
    match = fc.matches(pdf)
    assert match is not None
    assert match.group("g") == "from pdfminer"
    assert calls == {"pdftotext": 0, "pdfminer": 1}


def test_pdf_extractor_pdftotext_bypasses_auto_fallback(tmp_path, monkeypatch):
    """Setting `pdf_extractor: pdftotext` must always use pdftotext, even
    if the auto-detector would have picked pdfminer. (Lets users surface
    a clear error when pdftotext is missing rather than silently
    switching backends.)"""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"pdftotext": 0, "pdfminer": 0}

    def fake_pdftotext(path, keep_layout):
        calls["pdftotext"] += 1
        return "from pdftotext"

    def fake_pdfminer(path):
        calls["pdfminer"] += 1
        return "from pdfminer"

    # Even if auto-detection says "no pdftotext available", explicit
    # selection must still call it.
    monkeypatch.setattr(filecontent_mod, "_pdftotext_available", lambda: False)
    monkeypatch.setattr(filecontent_mod, "_extract_with_pdftotext", fake_pdftotext)
    monkeypatch.setattr(filecontent_mod, "_extract_with_pdfminer", fake_pdfminer)

    fc = FileContent(expr=r"(?P<g>from\s+\w+)", pdf_extractor="pdftotext")
    fc.matches(pdf)
    assert calls == {"pdftotext": 1, "pdfminer": 0}


def test_pdf_extractor_rejects_unknown_value():
    """The Literal type guard should reject typos like 'pdf-miner'."""
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        FileContent(pdf_extractor="pdf-miner")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Extraction caching
# ---------------------------------------------------------------------------


def test_textract_caches_repeated_extraction(tmp_path, monkeypatch):
    """The same (file, options) is extracted once; repeats hit the cache.

    With many rules, a single PDF is otherwise re-extracted once per
    `filecontent` filter evaluation.
    """
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"pdfminer": 0}

    def fake_pdfminer(path):
        calls["pdfminer"] += 1
        return "from pdfminer"

    monkeypatch.setattr(filecontent_mod, "_extract_with_pdfminer", fake_pdfminer)
    filecontent_mod._cached_textract.cache_clear()

    a = filecontent_mod.textract(pdf, pdf_extractor="pdfminer")
    b = filecontent_mod.textract(pdf, pdf_extractor="pdfminer")

    assert a == b == "from pdfminer"
    assert calls["pdfminer"] == 1  # second call served from cache


def test_textract_reextracts_after_mtime_change(tmp_path, monkeypatch):
    """A file modified mid-run (new mtime) must not be served stale."""
    import os

    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"pdfminer": 0}

    def fake_pdfminer(path):
        calls["pdfminer"] += 1
        return f"content-{calls['pdfminer']}"

    monkeypatch.setattr(filecontent_mod, "_extract_with_pdfminer", fake_pdfminer)
    filecontent_mod._cached_textract.cache_clear()

    first = filecontent_mod.textract(pdf, pdf_extractor="pdfminer")
    os.utime(pdf, ns=(5_000_000_000, 5_000_000_000))  # bump mtime
    second = filecontent_mod.textract(pdf, pdf_extractor="pdfminer")

    assert calls["pdfminer"] == 2  # mtime change forced a re-extract
    assert first != second


def test_textract_cache_keys_on_extractor_options(tmp_path, monkeypatch):
    """Different pdf_extractor / keep_layout must not collide in the cache."""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"pdftotext": 0, "pdfminer": 0}
    monkeypatch.setattr(filecontent_mod, "_pdftotext_available", lambda: True)
    monkeypatch.setattr(
        filecontent_mod,
        "_extract_with_pdftotext",
        lambda path, keep_layout: calls.__setitem__("pdftotext", calls["pdftotext"] + 1)
        or "tt",
    )
    monkeypatch.setattr(
        filecontent_mod,
        "_extract_with_pdfminer",
        lambda path: calls.__setitem__("pdfminer", calls["pdfminer"] + 1) or "mn",
    )
    filecontent_mod._cached_textract.cache_clear()

    assert filecontent_mod.textract(pdf, pdf_extractor="pdfminer") == "mn"
    assert filecontent_mod.textract(pdf, pdf_extractor="pdftotext") == "tt"
    # distinct keys -> both backends ran exactly once, no cross-contamination
    assert calls == {"pdftotext": 1, "pdfminer": 1}


def test_filecontent_extracts_once_across_multiple_filters(tmp_path, monkeypatch):
    """Two filecontent filters over the same PDF extract it once, not twice."""
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF")

    calls = {"n": 0}

    def fake_pdfminer(path):
        calls["n"] += 1
        return "Invoice 123 from MegaCorp"

    monkeypatch.setattr(filecontent_mod, "_extract_with_pdfminer", fake_pdfminer)
    filecontent_mod._cached_textract.cache_clear()

    fc1 = FileContent(expr=r"Invoice\s+(?P<num>\d+)", pdf_extractor="pdfminer")
    fc2 = FileContent(expr=r"from\s+(?P<vendor>\w+)", pdf_extractor="pdfminer")
    assert fc1.matches(pdf) is not None
    assert fc2.matches(pdf) is not None

    assert calls["n"] == 1  # both filters shared one extraction
