"""Exercise the HTML CLI, page coverage and portable aliases with invented books."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "04_ops/scripts"))
import consulta_sala
import radar_comencion
import radar_cruce_html


@pytest.fixture
def matrix(tmp_path, monkeypatch):
    monkeypatch.setattr(radar_comencion, "KB", tmp_path)
    monkeypatch.setattr(radar_cruce_html, "KB", tmp_path)
    raw = tmp_path / "01_raw"
    raw.mkdir()
    book = raw / "ensayo-pdf.md"
    book.write_text("<!-- pdf_page: 1 -->\nVega y Lago.\n" + "Una idea por línea.\n" * 50
                    + "<!-- pdf_page: 2 -->\nRío discute el método.\n"
                    + "<!-- pdf_page: 3 -->\nNotes\nLago comenta a Vega.\n"
                    + "<!-- pdf_page: 4 -->\nIndex\nLago.\n", encoding="utf-8")
    (raw / "ensayo.pdf").write_bytes(b"%PDF-1.4\n")
    book.with_suffix(".meta.json").write_text(json.dumps({"original_copy": "01_raw/ensayo.pdf"}))
    out = tmp_path / "matriz"
    monkeypatch.setattr(sys, "argv", ["radar_comencion.py", "--raiz", str(raw), "Vega", "Río|Rio",
                                      "--frente", "Lago", "--minimo-lado", "1", "--muestra", "1",
                                      "--memoria", str(tmp_path / "cache.json"), "--html", str(out)])
    radar_comencion.main()
    return out


def test_all_nonzero_body_cells_have_passages(matrix):
    html = (matrix / "index.html").read_text(encoding="utf-8")
    assert "../index.html" not in html
    assert "@font-face" not in html and ".woff" not in html and not (matrix / "fonts").exists()
    for font in ("Georgia,serif", "Consolas,monospace", "system-ui,sans-serif"):
        assert font in html
    data = (matrix / "datos.js").read_text(encoding="utf-8")
    book, = json.loads(data.removeprefix("window.CRUCE = ").rstrip(";\n"))["libros"]
    assert book["cuerpo"] == {"Vega": 1, "Lago": 1, "Río": 1}
    assert book["notas"] == {"Vega": 1, "Lago": 1}
    assert book["cola"]["Lago"] == 1 and book["puentes"] == book["puentes_notas"] == 1
    for name in book["cuerpo"]:
        assert any(not h["notas"] and name in h["autores"] and name in h["por_autor"].get(name, h["pasaje"])
                   for h in book["hojas"])
    assert {h["enlace"] for h in book["hojas"]} == {f"pdf/1.pdf#page={n}" for n in (1, 2, 3)}
    for field in ["pdf", "capa"]:
        assert (matrix / book[field]).is_file()
    radar_cruce_html.generar(matrix, [], {}, {})
    assert not (matrix / book["pdf"]).exists()
    assert not (matrix / book["capa"]).exists()
    assert (matrix.parent / "01_raw/ensayo.pdf").read_bytes().startswith(b"%PDF")


def test_static_javascript_and_author_search(matrix):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is optional")
    html = (matrix / "index.html").read_text(encoding="utf-8")
    script = matrix / "matrix.js"
    script.write_text(re.search(r"<script>(.*?)</script>", html, re.S)[1], encoding="utf-8")
    subprocess.run([node, "--check", script], check=True)
    runner = matrix / "exercise.cjs"
    runner.write_text(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
global.window = global;
global.document = {querySelector(key) {
  if (!elements.has(key)) elements.set(key, {value: '', setAttribute() {}});
  return elements.get(key);
}, querySelectorAll() {return []}};
for (const file of ['datos.js', 'matrix.js']) vm.runInThisContext(fs.readFileSync(file, 'utf8'));
const input = document.querySelector('#busca');
input.value = 'rio';
input.oninput();
assert.match(document.querySelector('tbody').innerHTML, /ensayo/);
vm.runInThisContext("autor='Río'; lector()");
assert.match(document.querySelector('#lector').innerHTML, /pdf\/1\.pdf#page=2/);
assert.match(document.querySelector('#lector').innerHTML, /discute el método/);
input.value = 'absent';
input.oninput();
assert.equal(document.querySelector('tbody').innerHTML, '');
""", encoding="utf-8")
    subprocess.run([node, runner], cwd=matrix, check=True)


def test_link_copy_fallback_preserves_both_originals(tmp_path, monkeypatch):
    first, second = tmp_path / "one.md", tmp_path / "two.md"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    dest = tmp_path / "out" / "1.md"
    consulta_sala._enlazar_en_radar(first, dest)

    def unavailable(*args, **kwargs):
        raise OSError("link unavailable")

    monkeypatch.setattr(consulta_sala.os, "link", unavailable)
    monkeypatch.setattr(Path, "symlink_to", unavailable)
    consulta_sala._enlazar_en_radar(second, dest)
    assert dest.read_bytes() == second.read_bytes() == b"second"
    assert not dest.samefile(second) and first.read_bytes() == b"first"
