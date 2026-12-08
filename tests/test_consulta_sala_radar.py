"""Exercise room rebuilding through the public commands, in a standalone library."""
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "04_ops/scripts"))
import sala


@pytest.fixture
def library(tmp_path):
    scripts = ["sala.py", "consulta_sala.py", "consulta_sala.js", "consulta_sala.html", "radar_comencion.py"]
    for name in ["palabras_partidas.py", "fidelidad_capa.py", "buscar_tolerante.py",
                 *["04_ops/scripts/" + s for s in scripts]]:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    for folder in ["01_raw/books", "02_wiki/fuentes", "02_wiki/indices", "04_ops/salas"]:
        (tmp_path / folder).mkdir(parents=True)
    raw = tmp_path / "01_raw/books"
    text = ("<!-- pdf_page: 2 -->\nVega propone una lectura — en dos tiempos: ida y vuelta.\n" + "Desarrollo.\n" * 40
            + "<!-- pdf_page: 3 -->\nNotas\nVega y Lago.\n")
    (raw / "sin-ficha.md").write_text(text, encoding="utf-8")
    (raw / "original.pdf").write_bytes(b"%PDF-1.4\n")
    (raw / "sin-ficha.meta.json").write_text(json.dumps({"original_copy": "01_raw/books/original.pdf"}))
    for name in ("dentro", "fuera"):
        (raw / f"{name}.md").write_text(text, encoding="utf-8")
        (tmp_path / f"02_wiki/fuentes/{name}.md").write_text(
            f"---\ndominio: {name}\nfuentes:\n  - 01_raw/books/{name}.md\n---\n# Estudio [{name}]\n", encoding="utf-8")
    return tmp_path


def run_room(library, script):
    env = dict(os.environ, PATH="", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    result = subprocess.run([sys.executable, library / f"04_ops/scripts/{script}.py", "estudio"],
                            cwd=library.parent, env=env, capture_output=True, encoding="utf-8", check=True)
    return result.stdout


@pytest.mark.parametrize("definition", [
    {"etiqueta": "dentro", "vocabulario": "ninguno", "umbral_ficha": 2, "umbral_raw_por_mil": 2,
     "ratificados": [], "descartados": [], "subtemas": []},
    {"miembros": {"dentro": ["curso"]}, "listas": {"curso": {"etiqueta": "Curso", "nombre": "Curso",
                                                            "fuente": "lista.md"}}, "subtemas": []},
    {"programa": {"nombre": "Curso", "fuente": "programa.md"},
     "obras": {"dentro": {"ficha": "dentro", "titulo": "Estudio", "testigo": "01_raw/books/dentro.md"}},
     "clases": [{"n": 1, "fecha": "", "titulo": "Leyendo", "pregunta": "", "lecturas": [["dentro", "Prólogo"]]}]}
], ids=["topic", "list", "syllabus"])
def test_first_seen_body_samples_and_html_rebuild(library, definition):
    path = library / "04_ops/salas/estudio.json"
    config = dict(definition, titulo="Estudio", radar={"autores": ["Vega", "Lago"], "minimo": 2})
    path.write_text(json.dumps(config), encoding="utf-8")
    run_room(library, "sala")
    out = library / "tmp/consulta-sala-estudio"
    assert not out.exists()
    index = library / "02_wiki/indices/sala-estudio.md"
    index_text = index.read_text(encoding="utf-8")
    today = date.today().isoformat()
    assert index_text.count("en el radar desde " + today) == 2
    index.write_text(index_text.replace("en el radar desde " + today, "en el radar desde 2001-01-01"), encoding="utf-8")
    run_room(library, "consulta_sala")
    datafile = out / "datos.js"
    radar = json.loads(datafile.read_text(encoding="utf-8").removeprefix("window.SALA = ").rstrip(";\n"))["radar"]
    loose, = radar["sin_ficha"]
    catalogued, = radar["con_ficha"]
    assert loose["desde"] == catalogued["desde"] == "2001-01-01"
    assert catalogued["ficha"] == "fuera" and catalogued["titulo"] == "Estudio [fuera]"
    body, notes = loose["hojas"]
    assert body["hoja"] == "PDF p. 2" and notes["hoja"] == "PDF p. 3 [notas]"
    assert "en dos tiempos: ida y vuelta" in body["pasaje"]
    assert [h["enlace"] for h in (body, notes)] == [f"radar/0.pdf#page={n}" for n in (2, 3)]
    assert (out / loose["pdf"]).read_bytes() == (library / "01_raw/books/original.pdf").read_bytes()

    # Stale generation dates must not cause an otherwise identical reader to be rewritten.
    index.write_text(re.sub(r"(?<= el )\d{4}-\d{2}-\d{2}", "2001-01-01", index.read_text(encoding="utf-8")),
                     encoding="utf-8")
    before = datafile.stat().st_mtime_ns
    assert "0 ficheros medidos de nuevo" in run_room(library, "sala")
    assert datafile.stat().st_mtime_ns == before
    assert index.read_text(encoding="utf-8").count("en el radar desde 2001-01-01") == 2
    new_book = library / "01_raw/books/nuevo.md"
    new_book.write_text("Vega y Lago proponen algo.", encoding="utf-8")
    run_room(library, "sala")
    updated = json.loads(datafile.read_text(encoding="utf-8").removeprefix("window.SALA = ").rstrip(";\n"))
    dates = {r["raw"]: r["desde"] for r in updated["radar"]["sin_ficha"]}
    assert dates == {"01_raw/books/nuevo.md": today, "01_raw/books/sin-ficha.md": "2001-01-01"}
    del config["radar"]
    path.write_text(json.dumps(config), encoding="utf-8")
    run_room(library, "sala")
    assert "## El radar" not in index.read_text(encoding="utf-8")
    assert "radar" not in json.loads(datafile.read_text(encoding="utf-8").removeprefix("window.SALA = ").rstrip(";\n"))
    assert not list((out / "radar").iterdir())
    assert (library / "01_raw/books/original.pdf").is_file()


def test_reader_opens_note_and_keeps_epub_folios_separate(library):
    raw = library / "01_raw/books"
    (raw / "cuaderno.md").write_text("<!-- page: 9 -->\nLago y Vega.", encoding="utf-8")
    (raw / "cuaderno.meta.json").write_text('{"input_extension": ".epub"}')
    config = {"titulo": "Estudio", "miembros": {}, "listas": {}, "subtemas": [],
              "radar": {"autores": ["Lago", "Vega"], "minimo": 2}}
    (library / "04_ops/salas/estudio.json").write_text(json.dumps(config), encoding="utf-8")
    run_room(library, "sala")
    run_room(library, "consulta_sala")
    out = library / "tmp/consulta-sala-estudio"
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is optional")
    runner = out / "reader.cjs"
    runner.write_text(r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
global.window = global;
const elements = new Map();
global.document = {getElementById(id) {
  if (!elements.has(id)) elements.set(id, {addEventListener(type, fn) {this[type] = fn}});
  return elements.get(id);
}};
for (const file of ['datos.js', 'consulta_sala.js']) vm.runInThisContext(fs.readFileSync(file, 'utf8'));
vm.runInThisContext(fs.readFileSync('index.html', 'utf8').match(/<script>([\s\S]*?)<\/script>/)[1]);
const shelf = document.getElementById('estante');
assert.match(shelf.innerHTML, /data-radar="sin_ficha"/);
function select(raw) {
  const i = SALA.radar.sin_ficha.findIndex(c => c.raw.endsWith('/'+raw));
  assert.ok(i >= 0);
  const button = {dataset: {radar: 'sin_ficha', i}};
  shelf.click({target: {closest(s) {return s === '[data-radar]' ? button : null}}});
  return document.getElementById('lector').innerHTML;
}
const pdf = select('sin-ficha.md');
assert.match(pdf, /PDF p\. 3 \[notas\][^<]+<a href="radar\/\d+\.pdf#page=3"/);
const epub = select('cuaderno.md');
assert.match(epub, /Hoja 9/);
assert.doesNotMatch(epub, /PDF p\.|#page=/);
""", encoding="utf-8")
    subprocess.run([node, runner], cwd=out, check=True)


def test_generation_line_is_excluded_from_fingerprint():
    page = "# Sala\n> Generada por sala el 2001-01-01\n\n## El radar\nUn candidato\n"
    assert sala.huella_pagina(page) == sala.huella_pagina(page.replace("2001", "2020"))
    assert sala.huella_pagina(page) != sala.huella_pagina(page.replace("Un candidato", "Dos candidatos"))
