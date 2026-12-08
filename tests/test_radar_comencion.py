"""Synthetic witnesses for the co-mention scan and its incremental cache."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "04_ops/scripts"))
import radar_comencion as radar


def test_byte_positions_and_python_fallback(tmp_path, monkeypatch):
    book = tmp_path / "Étude mixte.md"
    text = "\ufeffPréface. Rivière7. RIVIÈRE. Rivièrean. rivière. Ri\xad\r\nvière. Ri vière.\r\n"
    data = text.encode()
    book.write_bytes(data)
    for rel in ("reference-links/trace.md", ".privé/x.md", ".brouillon.md", "autre.txt"):
        path = tmp_path / rel
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
    authors = {"Rivière": ["Rivière", "Riviere"]}
    fast = radar.radar(tmp_path, authors)
    files = radar.listar_md(tmp_path)
    monkeypatch.setattr(radar.shutil, "which", lambda _: None)
    assert radar.listar_md(tmp_path) == files == {str(book): [len(data), book.stat().st_mtime_ns]}
    assert radar.radar(tmp_path, authors) == radar.radar([book], authors) == fast
    row, = fast
    assert row.cuerpo == {"Rivière": 3}
    assert row.mirar == {"Rivière": 1}
    assert [offset for offset, _ in row.lugares] == [
        data.index("Rivière7".encode()), data.index("RIVIÈRE".encode()), data.index("Ri\xad".encode())]


@pytest.mark.parametrize("marker", ["## PDF page 6", "<!-- pdf_page: 006 | printed_page: iv -->"])
def test_repeated_final_bibliography_starts_at_its_page(marker):
    body = "Línea del ensayo.\n" * 55
    tail = marker + "\nRiver, A.\nBibliography\n" + "Bibliography\nRiver, A.\n" * 3
    main, end, reason = radar.partir(body + tail)
    assert (main, end) == (body, tail)
    assert "por capítulo" not in reason


def test_chapter_bibliographies_leave_later_prose_in_body():
    chapter = "Texto del capítulo.\n" * 15 + "References\nRiver, A.\n"
    body = chapter * 4
    tail = "Índice de nombres\nRiver, 2, 4.\n"
    main, end, reason = radar.partir(body + tail)
    assert (main, end) == (body, tail)
    assert "por capítulo" in reason


def test_body_endnotes_index_and_bridges(tmp_path):
    book = tmp_path / "lecciones.md"
    book.write_text("<!-- pdf_page: 4 -->\nVega y Lago.\n" + "Argumento del capítulo.\n" * 50
                    + "<!-- pdf_page: 5 -->\nVega.\n<!-- pdf_page: 6 -->\nNotas al final\nLago y Vega.\n"
                    + "<!-- pdf_page: 7 -->\nVega.\nBibliografía\nLago.\nÍndice de nombres\nVega.\n",
                    encoding="utf-8")
    sides = {"Vega": "A", "Lago": "B"}
    rows = radar.radar(tmp_path, {a: [a] for a in sides})
    candidates = radar.cruce(rows, {"Vega"}, {"Lago"}, 1)
    work, = radar.enriquecer_cruce(candidates, sides, {}, {})
    assert work.cuerpo_puro == {"Vega": 2, "Lago": 1}
    assert work.notas == {"Vega": 1, "Lago": 1}
    assert work.fila.cola == {"Vega": 2, "Lago": 1}
    assert (work.hojas_puente, work.hojas_puente_notas) == (1, 1)
    assert [(h.pagina_pdf, h.notas) for h in work.hojas] == [(4, False), (5, False), (6, True)]
    assert radar.es_hoja_de_notas("1. Lago, 1950.\n2. Vega, 1980.\n3. Otra edición.")
    assert not radar.es_hoja_de_notas("Vega (1980) comenta a Lago en una frase.")
    scattered = ("Prosa.\n" * 20 + "Notas\n1. Vega.\n") * 2 + "Prosa.\n" * 30
    assert radar.corte_notas(scattered.encode())[0] == len(scattered)


def test_cache_rescans_only_changed_witnesses(tmp_path, monkeypatch):
    monkeypatch.setattr(radar.shutil, "which", lambda _: None)
    root = tmp_path / "01_raw"
    root.mkdir()
    book = root / "Primer Libro.md"
    book.write_text("Lago y Vega.", encoding="utf-8")
    empty = root / "otro.md"
    empty.write_text("Sin menciones.", encoding="utf-8")
    cache = tmp_path / "cache" / "radar.json"
    authors = {"Vega": ["Vega"], "Lago": ["Lago"]}
    rows, n = radar.radar_memorizado(root, authors, cache)
    assert n == 2 and rows[0].ruta.name == book.name
    assert radar.radar_memorizado(root, authors, cache) == (rows, 0)
    empty.unlink()
    book.write_text("Lago y Vega y Lago.", encoding="utf-8")
    updated, n = radar.radar_memorizado(root, authors, cache)
    assert n == 1 and updated[0].cuerpo["Lago"] == 2
    assert radar.radar_memorizado(root, {"Sol": ["Sol"]}, cache) == ([], 1)


def test_single_thread_cli_uses_cache_and_samples(tmp_path, monkeypatch, capsys):
    book = tmp_path / "Texto.md"
    book.write_text("<!-- pdf_page: 8 -->\nLago y Vega.", encoding="utf-8")
    monkeypatch.setattr(radar, "KB", tmp_path)
    monkeypatch.setattr(sys, "argv", ["radar_comencion.py", "--raiz", str(tmp_path), "--memoria",
                                      str(tmp_path / "radar.json"), "--muestra", "1", "--minimo", "2", "Vega", "Lago"])
    radar.main()
    assert "PDF p. 8" in capsys.readouterr().out
    radar.main()
    assert "Ficheros medidos de nuevo: 0" in capsys.readouterr().out


def test_witness_identity_comes_from_sources_then_stem(tmp_path, monkeypatch):
    monkeypatch.setattr(radar, "KB", tmp_path)
    raw = tmp_path / "01_raw/books"
    cards = tmp_path / "02_wiki/fuentes"
    raw.mkdir(parents=True)
    cards.mkdir(parents=True)
    names = ["tratado-pdf", "otra-capa", "tratado-epub", "tratado-fr", "suelto-5mb", "suelto-15mb"]
    for name in names:
        (raw / (name + ".md")).write_text("<!-- pdf_page: 2 -->\nVega y Lago.", encoding="utf-8")
    (raw / "original.pdf").write_bytes(b"%PDF-1.4\n")
    (raw / "tratado-pdf.meta.json").write_text(json.dumps({"original_copy": "01_raw/books/original.pdf"}))
    (cards / "tratado.md").write_text("---\nfuentes:\n  - 01_raw/books/tratado-pdf.md\n"
                                      "  - 01_raw/books/otra-capa.md\n---\n# Tratado\n"
                                      "Comparación con 01_raw/books/tratado-fr.md.\n", encoding="utf-8")
    fichas = radar.fichas_por_raw()
    assert set(fichas) == {"01_raw/books/tratado-pdf.md", "01_raw/books/otra-capa.md"}
    sides = {"Vega": "A", "Lago": "B"}
    rows = radar.radar(raw, {a: [a] for a in sides})
    works = radar.enriquecer_cruce(radar.cruce(rows, {"Vega"}, {"Lago"}, 1), sides, fichas, {"tratado": ["lecturas"]})
    assert len(works) == 3
    by_card = next(w for w in works if w.ficha)
    assert by_card.raw == "01_raw/books/tratado-pdf.md"
    assert set(by_card.otros_testigos) == {"01_raw/books/otra-capa.md", "01_raw/books/tratado-epub.md"}
    assert by_card.unidos_por_nombre == ["01_raw/books/tratado-epub.md"]
    assert by_card.cuerpo_puro == {"Vega": 1, "Lago": 1} and by_card.salas == ["lecturas"]
    loose = next(w for w in works if "suelto" in w.raw)
    assert loose.otros_testigos == loose.unidos_por_nombre and len(loose.otros_testigos) == 1
