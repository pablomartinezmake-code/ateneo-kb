"""Numeric page diagnostics written to EPUB sidecars."""
import json
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ingest_to_raw as ingest


def test_page_model_counts_only_numeric_gaps_and_excess_anchors(tmp_path, monkeypatch):
    labels = ("iv", "9", "013", "13", "13", "10a")
    epub = tmp_path / "prueba.epub"
    with zipfile.ZipFile(epub, "w") as archive:
        archive.writestr("chapter.xhtml", "<html><body>" + "".join(
            f'<span role="doc-pagebreak" title="{label}"></span><p>Texto.</p>' for label in labels
        ) + "</body></html>")
    monkeypatch.setattr(sys, "argv", ["ingest_to_raw.py", str(epub), "--out", str(tmp_path),
                                      "--stem", "test", "--skip-original-copy", "--write-meta"])
    ingest.main()
    model = json.loads((tmp_path / "test.meta.json").read_text(encoding="utf-8"))["page_model"]
    assert (model["printed_page_anchors"], model["first"], model["last"]) == (6, "iv", "10a")
    assert (model["min_numeric_page"], model["max_numeric_page"]) == (9, 13)
    assert model["duplicate_numeric_page_anchors"] == 2
    assert model["missing_numeric_pages"] == 3
