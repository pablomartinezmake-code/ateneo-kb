#!/usr/bin/env python3
"""Radar de co-mención: qué textos nombran a varios autores de un hilo.

Evgeny Morozov propuso en X (2026-12-06) buscar literatura secundaria cruzando
los autores citados por distintas escuelas. Aquí se buscan nombres: nombrar no es
citar. Un pasaje puede discutir una obra, descartarla o nombrarla de pasada.

Un autor admite variantes («Seán Burke|Burke, Seán»). Las mayúsculas, el genitivo
y una llamada de nota pegada al apellido cuentan; un derivado como «Foucaultian»
no. Un guion blando dentro del apellido es seguro, un espacio del OCR exige
revisión («Ten en cuenta» también podría leerse como «Tenen»).

El recuento de un hilo separa cuerpo y notas de la bibliografía final y el índice.
Con --frente distingue además notas finales y hojas dominadas por referencias.
Una hoja puente reúne nombres de ambas escuelas. Sin paginación se usan bloques
de 3.000 bytes. Cada obra aporta los recuentos de un solo testigo. --muestra
enseña los pasajes y --html genera la matriz estática del cruce.
"""
from __future__ import annotations

import argparse
import bisect
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

KB = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(KB))
import buscar_tolerante as B  # noqa: E402

VERSION = "2026-12-06.4"
UMBRAL_COLA = 0.6
MARGEN_INICIO = 0.03  # lo que cae antes es el índice general: no hace manual

_BIB = re.compile(
    r"^\s*(?:#+\s*)?(?:select\s+)?(?:bibliograf[ií]a|bibliography|bibliographie|references|works\s+cited|"
    r"obras\s+citadas|referencias(?:\s+bibliogr[áa]ficas)?)\s*$", re.IGNORECASE)
_INDICE = re.compile(
    r"^\s*(?:#+\s*)?(?:index|index\s+of\s+names|name\s+index|index\s+des\s+noms|indice\s+dei\s+nomi|"
    r"[íi]ndice\s+(?:onom[áa]stico|de\s+nombres|de\s+autores|anal[íi]tico|alfab[ée]tico))\s*$", re.IGNORECASE)
# Una llamada de nota pegada al apellido («Foucault7»): se separa antes de buscar para que el límite de palabra la vea.
_LLAMADA_PEGADA = re.compile(r"(?<=[^\W\d_])(?=\d)")
# Lo mismo, leído desde la cifra: «una cifra con letra delante» pasa a «espacio + cifra». Una cifra no es letra, así
# que dos inserciones nunca se pisan y el texto resultante es idéntico; pero el patrón empieza por \d y el motor
# salta de cifra en cifra en vez de probar dos miradas en cada carácter de la ventana.
_CIFRA_TRAS_LETRA = re.compile(r"(\d)(?<=[^\W\d_]\d)")
_SEGUROS = {"entera", "guion blando"}
_BLANCO_O_GUION_BLANDO = re.compile(r"[\s\xad]")
VENTANA = 200  # bytes a cada lado de la aparición que juzga juzgar_en
_MARCA_PAGINA = re.compile(r"^\s*(?:<!--\s*(?:pdf_)?page:\s*[^\s|>]+(?:[ \t]*\|[^>]+)?\s*-->|##\s+(?:Página PDF|PDF page)\s+\d+\b)")


def _separar_llamadas(texto: str) -> str:
    return _CIFRA_TRAS_LETRA.sub(r" \1", texto)


def _validos(texto: str, variantes: list[str]) -> dict[int, bool]:
    """inicio -> seguro, para cada aparición del autor con mayúscula inicial (texto ya con las llamadas separadas).
    Seguro: entero o partido por guion blando. A mirar: partido por espacios (el OCR, o una palabra que no es el
    autor: «Ten en cuenta»)."""
    vistos: dict[int, bool] = {}
    for variante in variantes:
        for h in B.hallazgos(texto, variante, plural="s?"):
            if h.inicio in vistos:
                continue
            compacto = _BLANCO_O_GUION_BLANDO.sub("", h.forma)
            if not compacto[:1].isupper():
                continue
            vistos[h.inicio] = h.seguro and h.motivo in _SEGUROS
    return vistos


def contar_autor(texto: str, variantes: list[str]) -> tuple[int, int]:
    """(seguros, a mirar) para un autor en un texto entero."""
    juicios = _validos(_separar_llamadas(texto), variantes)
    seguros = sum(juicios.values())
    return seguros, len(juicios) - seguros


def juzgar_en(datos: bytes, b: int, variantes: list[str]) -> bool | None:
    """¿Empieza en el byte b una aparición del autor? True seguro, False a mirar, None no es el autor.
    Juzga una ventana de unos cientos de bytes con la misma regla que contar_autor, no el libro entero."""
    s, e = max(0, b - VENTANA), min(len(datos), b + VENTANA)
    while s > 0 and (datos[s] & 0xC0) == 0x80:
        s -= 1
    while e < len(datos) and (datos[e] & 0xC0) == 0x80:
        e += 1
    antes = _separar_llamadas(datos[s:b].decode("utf-8", "replace"))
    despues = _separar_llamadas(datos[b:e].decode("utf-8", "replace"))
    return _validos(antes + despues, variantes).get(len(antes))


def contar_literal(texto: str, variantes: list[str]) -> int:
    """La búsqueda ingenua, para el canario: la variante tal cual, no seguida de letra.

    Es `(?<!\\w)V s?(?![^\\W\\d_])` con la mirada atrás puesta DESPUÉS de la variante, `V(?<!\\w V)`: como V ya está
    leída, «\\w y luego V» terminando ahí solo puede fallar por el carácter de antes, igual que el original. Mismas
    apariciones; pero un patrón que empieza por la letra deja al motor saltar de candidata en candidata en vez de
    probar la mirada atrás en cada carácter. En una biblioteca grande el canario pasó de ocupar casi todo el tiempo
    del radar a unos segundos. (Comprobar antes `v in texto` no ahorra: cuesta lo mismo que este barrido.)"""
    total = 0
    for v in variantes:
        e = re.escape(v)
        total += len(re.findall(rf"{e}(?<!\w{e})s?(?![^\W\d_])", texto))
    return total


def partir(texto: str) -> tuple[str, str, str]:
    """(cuerpo y notas, cola, motivo del corte)."""
    lineas, corte, motivo = _partir_lineas(texto)
    if corte is None:
        return texto, "", motivo
    return "".join(lineas[:corte]), "".join(lineas[corte:]), motivo


def _partir_lineas(texto: str) -> tuple[list[str], int | None, str]:
    """Lo que decide partir(): las líneas, la primera de la cola (None si no hay corte) y el motivo. El radar solo
    necesita la cola para saber el byte del corte; así no pega el cuerpo entero de cada libro para medirlo."""
    lineas = texto.splitlines(keepends=True)
    n = len(lineas)
    umbral = int(n * UMBRAL_COLA)
    # Las mismas pruebas, línea a línea, pero el bucle lo lleva C (map + compress) y no el intérprete.
    bib = list(itertools.compress(range(n), map(_BIB.match, lineas)))
    # Manual con referencias por capítulo: encabezados repartidos por el libro, no apiñados al final. Contar todos
    # confundía la cornisa «Bibliography» repetida en cada hoja de una bibliografía final.
    por_capitulo = sum(1 for i in bib if n * MARGEN_INICIO <= i < umbral) >= 2
    corte_bib = None if por_capitulo else next((i for i in bib if i >= umbral), None)
    corte_ind = next(itertools.compress(itertools.count(umbral),
                                        map(_INDICE.match, itertools.islice(lineas, umbral, None))), None)
    cortes = [c for c in (corte_bib, corte_ind) if c is not None]
    if not cortes:
        return lineas, None, "sin corte" + (" (bibliografías por capítulo)" if por_capitulo else "")
    corte = min(cortes)
    # Si el raw tiene hojas, se corta al principio de la hoja del encabezado: la capa puede poner el título al pie
    # de la hoja donde empieza la bibliografía.
    # Se busca la marca hacia atrás como mucho 400 líneas (una hoja); sin marca cerca, el corte no se mueve.
    corte = next((i for i in range(corte, max(-1, corte - 400), -1) if _MARCA_PAGINA.match(lineas[i])), corte)
    motivo = f"cola desde la línea {corte + 1} de {n}: «{lineas[corte].strip()}»"
    if por_capitulo:
        motivo += " (bibliografías por capítulo: solo se corta el índice)"
    return lineas, corte, motivo


@dataclass
class Fila:
    ruta: Path
    cuerpo: dict = field(default_factory=dict)   # autor -> seguros en cuerpo y notas
    cola: dict = field(default_factory=dict)     # autor -> seguros en la cola
    mirar: dict = field(default_factory=dict)    # autor -> a mirar (cuerpo + cola)
    motivo: str = ""
    canario: list = field(default_factory=list)
    lugares: list = field(default_factory=list)  # (byte, autor) de cada aparición segura en el cuerpo

    @property
    def autores_cuerpo(self) -> int:
        return sum(1 for v in self.cuerpo.values() if v)

    @property
    def autores_total(self) -> int:
        return sum(1 for a in set(self.cuerpo) | set(self.cola) if self.cuerpo.get(a) or self.cola.get(a))


def _prefiltro(variante: str) -> str:
    """El patrón tolerante sin el límite final: un superconjunto, para que rg no deje fuera «Foucault7»."""
    p = B.patron(variante, plural="s?").pattern
    return p[:-2] if p.endswith(r"\b") else p


# Both scanners use the same corpus, independent of local Git and ripgrep configuration.
_RG_FILES = ["--no-config", "--no-ignore", "--threads", "1", "-g", "*.md", "-g", "!.*", "-g", "!**/.*/**",
             "-g", "!**/reference-links/**"]


def _markdown_python(raiz: Path):
    if raiz.is_file():
        if raiz.suffix == ".md" and en_el_radar(raiz):
            yield raiz
        return
    if not raiz.is_dir():
        raise FileNotFoundError(raiz)
    for carpeta, directorios, nombres in os.walk(raiz):
        directorios[:] = [d for d in directorios if not d.startswith(".") and d != "reference-links"]
        for nombre in nombres:
            ruta = Path(carpeta) / nombre
            if nombre.endswith(".md") and not nombre.startswith(".") and not ruta.is_symlink() and en_el_radar(ruta):
                yield ruta


def apariciones(raiz: Path | list[Path], variantes: list[str]) -> dict[Path, list[int]]:
    """Bytes candidatos, antes del mismo juicio de mayúsculas, cortes y derivados en ambos motores."""
    raices = raiz if isinstance(raiz, list) else [raiz]
    raices = [r for r in raices if en_el_radar(r)]
    if not raices:
        return {}
    rg = shutil.which("rg")
    if not rg:
        patron = re.compile("|".join(_prefiltro(v) for v in variantes), re.I)
        salida = {}
        for directorio in raices:
            for ruta in _markdown_python(directorio):
                texto = ruta.read_bytes().decode("utf-8", "surrogateescape")
                posiciones = []
                anterior = offset = 0
                for m in patron.finditer(texto):
                    offset += len(texto[anterior:m.start()].encode("utf-8", "surrogateescape"))
                    posiciones.append(offset)
                    anterior = m.start()
                if posiciones:
                    salida[ruta] = posiciones
        return salida
    orden = [rg, *_RG_FILES, "--encoding", "none", "-a", "-U", "-i", "-o", "-b", "-0",
             "--no-heading", "--with-filename"]
    for v in variantes:
        orden += ["-e", _prefiltro(v)]
    orden += ["--", *map(str, raices)]
    r = subprocess.run(orden, capture_output=True)
    if r.returncode not in (0, 1):
        raise RuntimeError(f"rg falló: {r.stderr[:500]!r}")
    salida: dict[Path, list[int]] = {}
    for linea in r.stdout.split(b"\n"):
        ruta, sep, resto = linea.partition(b"\0")
        if not sep:
            continue   # segunda línea de una aparición partida en dos
        numero = resto.split(b":", 1)[0]
        if numero.isdigit():
            salida.setdefault(Path(os.fsdecode(ruta)), []).append(int(numero))
    return salida


def ordenar(filas: list[Fila]) -> list[Fila]:
    return sorted(filas, key=lambda f: (-f.autores_cuerpo, -f.autores_total, -sum(f.cuerpo.values()), str(f.ruta)))


def _clave(p: Path | str) -> str:
    return str(Path(p).absolute())


# Los rastros de búsqueda pueden nombrar todo el hilo sin ser una fuente.
CARPETAS_FUERA = {"reference-links"}


def en_el_radar(ruta: Path | str) -> bool:
    return not CARPETAS_FUERA.intersection(Path(ruta).parts)


def listar_md(raiz: Path) -> dict[str, list[int]]:
    """Tamaño y fecha de las capas Markdown visibles bajo la raíz elegida."""
    if not en_el_radar(raiz):
        return {}
    rg = shutil.which("rg")
    if rg:
        r = subprocess.run([rg, *_RG_FILES, "--files", "-0", "--", str(raiz)], capture_output=True)
        if r.returncode not in (0, 1):
            raise RuntimeError(f"rg --files falló: {r.stderr[:500]!r}")
        rutas = (Path(os.fsdecode(p)) for p in r.stdout.split(b"\0") if p)
    else:
        rutas = _markdown_python(raiz)
    salida = {}
    for ruta in rutas:
        st = ruta.stat()
        salida[_clave(ruta)] = [st.st_size, st.st_mtime_ns]
    return salida


MAX_LISTA_RG = 150  # más ficheros cambiados que esto: se recorre la carpeta entera (límite de la línea de órdenes)


def radar_memorizado(raiz: Path, autores: dict[str, list[str]], memoria: Path) -> tuple[list[Fila], int]:
    """El radar, guardando la fila de cada fichero mientras no cambie (tamaño y fecha). Devuelve (filas, mirados).

    Cambiar los autores o la versión invalida la caché. Borrarla solo cuesta tiempo.
    """
    clave = {"version": VERSION, "autores": autores}
    previa = json.loads(memoria.read_text(encoding="utf-8")) if memoria.exists() else {}
    ficheros = previa.get("ficheros", {}) if previa.get("clave") == clave else {}
    actuales = listar_md(raiz)
    cambiados = [p for p, firma in actuales.items() if ficheros.get(p, {}).get("firma") != firma]
    if cambiados:
        todo = len(cambiados) > MAX_LISTA_RG
        nuevas = {_clave(f.ruta): f for f in radar(raiz if todo else [Path(p) for p in cambiados], autores)}
        for p in (actuales if todo else cambiados):
            f = nuevas.get(p)
            ficheros[p] = {"firma": actuales[p], "fila": None if f is None else {
                "ruta": str(f.ruta.absolute()), "cuerpo": f.cuerpo, "cola": f.cola, "mirar": f.mirar, "motivo": f.motivo,
                "canario": f.canario, "lugares": f.lugares}}
    if cambiados or set(ficheros) != set(actuales) or previa.get("clave") != clave:
        ficheros = {p: ficheros[p] for p in actuales}
        memoria.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=memoria.parent) as carpeta:
            temporal = Path(carpeta) / "cache.json"
            temporal.write_text(json.dumps({"clave": clave, "ficheros": ficheros}, ensure_ascii=False),
                                encoding="utf-8")
            temporal.replace(memoria)
    filas = [Fila(ruta=Path(d["fila"]["ruta"]), cuerpo=d["fila"]["cuerpo"], cola=d["fila"]["cola"],
                  mirar=d["fila"]["mirar"], motivo=d["fila"]["motivo"], canario=d["fila"]["canario"],
                  lugares=[tuple(x) for x in d["fila"]["lugares"]])
             for d in ficheros.values() if d["fila"]]
    return ordenar(filas), len(cambiados)


def radar(raiz: Path | list[Path], autores: dict[str, list[str]]) -> list[Fila]:
    # Un ripgrep por autor, a la vez: cada proceso es independiente y el resultado se recoge en el orden de `autores`
    # (si uno falla, el error que sale es el del primero que falla en ese orden, como en el bucle de antes).
    with ThreadPoolExecutor(max_workers=max(1, min(len(autores), 8))) as pool:
        por_autor = dict(zip(autores, pool.map(lambda variantes: apariciones(raiz, variantes), autores.values())))
    rutas = sorted({r for ap in por_autor.values() for r in ap if en_el_radar(r)})
    filas = []
    for ruta in rutas:
        datos = ruta.read_bytes()
        texto = datos.decode("utf-8", "surrogateescape")   # sin traducir los saltos CRLF: los bytes tienen que casar
        lineas, linea_corte, motivo = _partir_lineas(texto)
        # El byte del corte, contado desde el final: `texto` vuelve a ser `datos` byte a byte al codificarlo con
        # surrogateescape, así que cuerpo = datos menos la cola, y la cola es la parte corta (o no hay).
        corte = len(datos) if linea_corte is None else \
            len(datos) - len("".join(lineas[linea_corte:]).encode("utf-8", "surrogateescape"))
        del lineas
        fila = Fila(ruta=ruta, motivo=motivo)
        for nombre, variantes in autores.items():
            s_c = s_f = dudosos = 0
            for b in sorted(set(por_autor[nombre].get(ruta, []))):
                juicio = juzgar_en(datos, b, variantes)
                if juicio is None:
                    continue
                if not juicio:
                    dudosos += 1
                elif b < corte:
                    s_c += 1
                    fila.lugares.append((b, nombre))
                else:
                    s_f += 1
            fila.cuerpo[nombre], fila.cola[nombre], fila.mirar[nombre] = s_c, s_f, dudosos
            if s_c + s_f + dudosos < contar_literal(texto, variantes):
                fila.canario.append(nombre)
        if fila.autores_total or any(fila.mirar.values()):
            filas.append(fila)
    return ordenar(filas)


_MARCA_PAGINA_BYTES = re.compile(
    rb"<!--[ \t]*(?:pdf_)?page:[ \t]*([^\s|>]+)(?:[ \t]*\|[^\n>]+)?[ \t]*-->|##[ \t]+(?:P\xc3\xa1gina PDF|PDF page)[ \t]+(\d+)")
BLOQUE_SIN_HOJAS = 3000  # bytes por «hoja» cuando el raw no tiene marcas de página
BYTES_POR_HOJA_MAX = 20000  # más bytes por marca que esto: las marcas no son hojas impresas


def cruce(filas: list[Fila], lado_a: set[str], lado_b: set[str], minimo_lado: int = 2) -> list[tuple[Fila, int, int]]:
    """Dos escuelas en vez de una lista: (fila, autores de A, autores de B), con `minimo_lado` o más de cada lado.

    Va delante el que tiene más fuerte su lado más flojo: 3 + 3 antes que 6 + 2. Es el «Balance» de Morozov (X,
    2026-12-06, «cross-examine citations to schools of thought»), con nombres en el cuerpo en vez de citas.
    """
    salida = []
    for f in filas:
        a = sum(1 for x in lado_a if f.cuerpo.get(x))
        b = sum(1 for x in lado_b if f.cuerpo.get(x))
        if a >= minimo_lado and b >= minimo_lado:
            salida.append((f, a, b))
    return sorted(salida, key=lambda t: (-min(t[1], t[2]), -(t[1] + t[2]),
                                         -min(sum(t[0].cuerpo[x] for x in lado_a), sum(t[0].cuerpo[x] for x in lado_b)),
                                         str(t[0].ruta)))


def salas_de_cada_cosa() -> dict[str, list[str]]:
    """ficha (slug) o raw (relativo, con /) -> salas que lo tienen.

    Las entradas con ficha se enlazan por su identificador, las demás por la ruta del raw.
    """
    mapa: dict[str, list[str]] = {}
    for pagina in sorted((KB / "02_wiki" / "indices").glob("sala-*.md")):
        texto, sala = pagina.read_text(encoding="utf-8"), pagina.stem.removeprefix("sala-")
        for titulo in ("## En la sala", "## En las listas, sin ficha"):
            if titulo not in texto:
                continue
            seccion = texto.split(titulo, 1)[1].split("\n## ", 1)[0]
            for cosa in set(re.findall(r"^- \[\[([^|\]]+)", seccion, re.M)) | set(
                    re.findall(r"01_raw/[^\s`|)\]]+?\.md", seccion)):
                if sala not in mapa.setdefault(cosa, []):
                    mapa[cosa].append(sala)
    return mapa


def salas_del_raw(rel: str, fichas: list[str] | None, mapa: dict[str, list[str]]) -> list[str]:
    salas = list(mapa.get(rel, []))
    for ficha in fichas or []:
        for s in mapa.get(ficha.removesuffix(".md"), []):
            if s not in salas:
                salas.append(s)
    return salas


_TITULO_NOTAS = re.compile(
    rb"[\n\f]([ \t]*(?:#{1,6}[ \t]+)?(?:\[\x60?)?"
    rb"(endnotes|n[ \t]*o[ \t]*t[ \t]*e[ \t]*s(?: et r\xc3\xa9f\xc3\xa9rences)?|notas(?: al final)?)"
    rb"(?:\x60?\]\([^\n)]*\))?[ \t]*\r?)(?=[\n\f]|$)", re.I)
_CORNISA_NOTAS = re.compile(r"(?im)^(?:[^\n]{0,12}\bnotes to (?:pages?|chapters?)\s+\d"
                            r"|[ \t]*(?:notes[ \t]+\d{1,4}|\d{1,4}[ \t]+notes)[ \t]*\r?$)")
_NUMERADA = re.compile(r"(?m)^[ \t]*(\d{1,3})(?:[.)]\s+|\t+|[ \t]*\r?$)")
_NUMERO_EN_LINEA = re.compile(r"(?:^|[.!?]\s+)(\d{1,3})\.\s+(?=[A-ZÀ-Ž“])")
_REFERENCIA = re.compile(r"(?m)^[ \t]*(?:[A-ZÀ-Ž][\w’'.-]+, [^\n]{1,85}?\b(?:18|19|20)\d\d\b|[—–]{2,}\.)")
_CITA = re.compile(r"\b(?:Press|ibid|op\. cit|ed[s.]?|trans\.|University|pp\.)\b|[“”]|\b(?:18|19|20)\d\d\b", re.I)


def es_hoja_de_notas(texto_hoja: str) -> bool:
    """Predominio de aparato. Una llamada en prosa o un año entre paréntesis no bastan."""
    if _CORNISA_NOTAS.search(texto_hoja):
        return True
    # Los enlaces a citas dentro de una frase también contienen "bibItem".
    # Solo cuentan como entradas los enlaces numerados que abren párrafo.
    if "](" in texto_hoja:
        entradas = re.findall(r"(?m)^[ \t]*(?:\[\d+\.?\]\([^\n)]*(?:-note-\d+|#n\d+)\)"
                              r"|\d+\.[ \t]*\[\d+\]\([^\n)]+\))[^\n]*", texto_hoja)
        if len(entradas) >= 2 and sum(map(len, entradas)) >= .45 * len(texto_hoja):
            return True
        # Índice local con enlaces de página del editor (Oxford EPUB).
        if texto_hoja.count("-milestone-") >= 6 and len(re.findall(r"\[\d+\]\([^)]+-milestone-", texto_hoja)) >= 6:
            return True
    entradas_bib = list(_REFERENCIA.finditer(texto_hoja))
    if len(entradas_bib) >= 4 and entradas_bib[0].start() < .48 * len(texto_hoja):
        return True
    # Bibliografías francesas: referencias encadenadas con rayas y páginas.
    if texto_hoja.count(" – ") >= 4 and len(re.findall(r"\bp\.\s*\d+", texto_hoja)) >= 4:
        return True
    for patron in (_NUMERADA, _NUMERO_EN_LINEA):
        entradas = list(patron.finditer(texto_hoja))
        if len(entradas) < 3 or entradas[0].start() > len(texto_hoja) * .48:
            continue
        referencias = []
        for x, y in zip(entradas, entradas[1:]):
            if int(y[1]) == int(x[1]) + 1 and _CITA.search(texto_hoja, x.end(), y.start()):
                referencias.append(x.start())
        if len(referencias) >= 2 and referencias[0] <= len(texto_hoja) * .48:
            return True
    return False


def corte_notas(datos: bytes, marcas=None) -> tuple[int, str]:
    """Byte de comienzo de las notas finales en el cuerpo cacheado, o su longitud."""
    if marcas is None:
        marcas = [m.start() for m in _MARCA_PAGINA_BYTES.finditer(datos)]
    titulos = [m for m in _TITULO_NOTAS.finditer(datos) if m.start() >= .03 * len(datos)]
    if not titulos:
        # El OCR pegó cornisa, folio y prosa; se exige una serie de cornisas al final.
        cornisas = list(re.finditer(rb"\x0cNotes to (?:Introduction|chapter \d|Conclusion)(?=\d)", datos, re.I))
        if len(cornisas) >= 3 and cornisas[0].start() >= len(datos) / 2:
            return cornisas[0].start(), "notas finales por serie de cornisas «Notes to…»"
        return len(datos), "sin encabezado de notas finales"
    primero = titulos[0]
    if primero.start() < len(datos) / 2 or any(
        b.start() - a.start() > max(18000, .06 * len(datos))
        for a, b in zip(titulos, titulos[1:])
    ):
        return len(datos), "encabezados de notas dispersos; clasificación por hoja"
    # En un volumen colectivo puede haber un único capítulo con el título «Notes».
    # La prosa de un capítulo posterior impide tratar el resto del volumen como notas.
    capitulos = re.compile(rb"(?im)^(?:#{1,4}[ \t]+)?(?:chapter|cap(?:i|\xc3\xad)tulo|chapitre)[ \t]+\d+\b[^\n]*\n")
    for capitulo in capitulos.finditer(datos, primero.end()):
        alrededor = datos[max(primero.end(), capitulo.start() - 3000):capitulo.end() + 3000]
        if _CORNISA_NOTAS.search(alrededor.decode("utf-8", "replace")):
            continue  # «Chapter 3» dentro de las notas finales
        comienzo = datos[capitulo.end():capitulo.end() + 1600].strip()
        if re.match(rb"[A-Z][^\n]{80}", comienzo) and not es_hoja_de_notas(comienzo.decode("utf-8", "replace")):
            return len(datos), "capítulo posterior a las notas; clasificación por hoja"
    inicio = primero.start(1)
    k = bisect.bisect_right(marcas, inicio) - 1
    if k >= 0 and inicio - marcas[k] <= BYTES_POR_HOJA_MAX:
        inicio = marcas[k]
    return inicio, f"notas finales desde byte {inicio} («{primero[2].decode('utf-8')}»)"


@dataclass
class Hoja:
    etiqueta: str
    pagina_pdf: int | None
    autores: list[str]
    menciones: int
    puente: bool
    notas: bool
    pasaje: str
    por_autor: dict[str, str] = field(default_factory=dict)


def _pasaje(datos, apar, inicio, fin, lados, ancho):
    veces = Counter(a for _, a in apar)
    pares = [(q - p, veces[a] + veces[b], p, q) for (p, a), (q, b) in zip(apar, apar[1:])
             if lados and lados.get(a) != lados.get(b)]
    if pares:
        distancia, _, p, q = min(pares)
        if distancia > 2 * ancho - 40:
            ventanas = [(p - ancho // 2, p + ancho // 2), (q - ancho // 2, q + ancho // 2)]
        else:
            centro = (p + q) // 2
            ventanas = [(centro - ancho, centro + ancho)]
    else:
        centro, _ = min(apar, key=lambda x: (veces[x[1]], x[1], x[0]))
        ventanas = [(centro - ancho, centro + ancho)]
    trozos = []
    for izq, der in ventanas:
        fragmento = datos[max(inicio, izq):min(fin, der)].decode("utf-8", "ignore")
        fragmento = re.sub(r"<!--.*?-->|^## (?:Página PDF|PDF page)[^\n]*", " ", fragmento, flags=re.M)
        fragmento = re.sub(r"\[([^\]\n]+)\]\([^)\n]*\)", r"\1", fragmento)
        fragmento = re.sub("\u00ad[ \t]*\r?\n[ \t]*", "", fragmento).replace("\u00ad", "")
        trozos.append(" ".join(fragmento.split()))
    return "…" + " […] ".join(trozos) + "…"


def analizar_hojas(datos, lugares, lados=None, *, fin=None, distinguir=True, epub=False, ancho=200):
    fin = len(datos) if fin is None else fin
    marcas = []
    for m in _MARCA_PAGINA_BYTES.finditer(datos):
        if m[2] and m.start() and datos[m.start() - 1] not in (10, 12, 13):
            continue  # encabezado Markdown a comienzo de línea
        if marcas and (m[1] or m[2]) == (marcas[-1][1] or marcas[-1][2]):
            continue  # cabeceras izquierda/derecha de una misma página física
        marcas.append(m)
    if marcas and len(datos) / len(marcas) > BYTES_POR_HOJA_MAX:
        marcas = []
    inicios = [m.start() for m in marcas]
    corte, motivo = corte_notas(datos[:fin], inicios) if distinguir else (fin, "")
    grupos = {}
    for b, autor in sorted(lugares):
        if marcas:
            k = bisect.bisect_right(inicios, b) - 1
            inicio = inicios[k] if k >= 0 else 0
            final = inicios[k + 1] if k + 1 < len(marcas) else fin
            numero = (marcas[k][1] or marcas[k][2]).decode("utf-8", "replace") if k >= 0 else ""
            pagina = int(numero) if numero.isascii() and numero.isdigit() and not epub else None
            etiqueta = (("PDF p. " if pagina is not None else "Hoja ") + numero
                        if numero else "antes de la primera hoja")
        else:
            inicio = b // BLOQUE_SIN_HOJAS * BLOQUE_SIN_HOJAS
            final, pagina = inicio + BLOQUE_SIN_HOJAS, None
            etiqueta = f"bytes {inicio}-"
        inicio = max(inicio, corte) if b >= corte else inicio
        final = min(final, fin) if b >= corte else min(final, corte)
        if not marcas:
            etiqueta = f"bytes {inicio}-{final - 1}"
        grupos.setdefault((inicio, final, etiqueta, pagina), []).append((b, autor))
    puro, notas, hojas = {}, {}, []
    for (inicio, final, etiqueta, pagina), apar in grupos.items():
        es_nota = inicio >= corte or (distinguir and es_hoja_de_notas(datos[inicio:final].decode("utf-8", "replace")))
        cuenta = notas if es_nota else puro
        for _, a in apar:
            cuenta[a] = cuenta.get(a, 0) + 1
        autores = sorted({a for _, a in apar})
        puente = bool(lados and {lados[a] for a in autores} == {"A", "B"})
        pasaje = _pasaje(datos, apar, inicio, final, lados, ancho)
        por_autor = {}
        if lados and len(autores) > 1:
            for autor in autores:
                pares = [(pos, a) for pos, a in apar if a == autor or lados[a] != lados[autor]]
                if not any(lados[a] != lados[autor] for _, a in pares):
                    pares = [(pos, a) for pos, a in apar if a == autor]
                por_autor[autor] = _pasaje(datos, pares, inicio, final, lados, ancho)
        hojas.append(Hoja(etiqueta, pagina, autores, len(apar), puente, es_nota, pasaje, por_autor))
    hojas.sort(key=lambda h: (h.notas, not h.puente, -len(h.autores), -h.menciones))
    return puro, notas, hojas, motivo


def muestra(datos: bytes, lugares: list[tuple[int, str]], hojas: int = 3, ancho: int = 200,
            lados: dict[str, str] | None = None, distinguir_notas: bool = False, *,
            epub: bool = False) -> list[tuple[str, list[str], str]]:
    distinguir = distinguir_notas or bool(lados)
    fin = None
    if distinguir:
        cuerpo, _, _ = partir(datos.decode("utf-8", "surrogateescape"))
        fin = len(cuerpo.encode("utf-8", "surrogateescape"))
    _, _, encontradas, _ = analizar_hojas(datos, lugares, lados, fin=fin, distinguir=distinguir, ancho=ancho, epub=epub)
    return [(h.etiqueta + (" [notas]" if h.notas else ""), h.autores, h.pasaje) for h in encontradas[:hojas]]


def fichas_por_raw() -> dict[str, list[str]]:
    """Solo el campo fuentes declara testigos. Una mención en prosa no establece identidad."""
    from sala import frontmatter, raws_de
    mapa: dict[str, list[str]] = {}
    for ficha in sorted((KB / "02_wiki" / "fuentes").glob("*.md")):
        for raw in set(raws_de(frontmatter(ficha.read_text(encoding="utf-8-sig")))):
            mapa.setdefault(raw, []).append(ficha.name)
    for raw, fichas in mapa.items():
        fichas.sort(key=lambda f: (Path(raw).stem.removesuffix("-pdf").removesuffix("-epub") != Path(f).stem, f))
    return mapa


@dataclass
class Obra:
    fila: Fila
    raw: str
    ficha: str
    salas: list[str]
    original: Path | None
    cuerpo_puro: dict
    notas: dict
    hojas: list[Hoja]
    motivo_notas: str
    otros_testigos: list[str] = field(default_factory=list)
    unidos_por_nombre: list[str] = field(default_factory=list)  # los otros testigos que no comparten ficha con él

    @property
    def hojas_puente(self):
        return sum(h.puente and not h.notas for h in self.hojas)

    @property
    def hojas_puente_notas(self):
        return sum(h.puente and h.notas for h in self.hojas)


COLA_DESCARGA = re.compile(r"-z-librarysk(?:-1libsk)?(?:-z-libsk)?$")
_SUFIJO_TESTIGO = re.compile(r"-(?:epub|pdf|pages|paginado|completo|web|text|\d+mb)$")


def tronco(raw: str) -> str:
    """El nombre del fichero sin lo que distingue un testigo de otro del mismo libro: formato (-epub, -pdf, -pdf-pages,
    -web), tamaño (-15mb), «-paginado», «-completo» y la cola de la descarga. «-fr» se queda: una traducción es otro
    libro."""
    t = COLA_DESCARGA.sub("", Path(raw).stem.lower())
    while (s := _SUFIJO_TESTIGO.sub("", t)) != t:
        t = s
    return t


def original_del_testigo(ruta: Path) -> tuple[Path | None, bool]:
    """Original conservado en la biblioteca y marca de EPUB para interpretar su paginación."""
    sidecar = ruta.with_suffix(".meta.json")
    meta = json.loads(sidecar.read_text(encoding="utf-8-sig")) if sidecar.is_file() else {}
    origen = meta.get("original_copy")
    original = (KB / origen).resolve() if origen else None
    if original and (not original.is_relative_to(KB) or not original.is_file()):
        original = None
    extension = meta.get("input_extension") or Path(origen or "").suffix
    return original, extension.lower() == ".epub"


def enriquecer_cruce(candidatos, lados, fichas, salas):
    """Una obra por libro. Primero une la ficha (su campo `fuentes`); un raw sin ficha se une por `tronco` a la obra
    con ficha del mismo nombre, si es una sola, o a los otros raws sin ficha del mismo nombre. Esa segunda unión es
    más débil que la ficha y queda declarada en `unidos_por_nombre`."""
    obras = {}
    leidas = []
    for fila, _, _ in candidatos:
        ruta = fila.ruta.resolve()
        raw = ruta.relative_to(KB).as_posix() if ruta.is_relative_to(KB) else str(ruta)
        ficha = next(iter(fichas.get(raw, [])), "")
        original, epub = original_del_testigo(ruta)
        datos = ruta.read_bytes()
        # La línea exacta de partir() está en la caché. splitlines conserva también los form feeds.
        m = re.match(r"cola desde la línea (\d+) de ", fila.motivo)
        fin = len(datos)
        if m:
            lineas = datos.decode("utf-8", "surrogateescape").splitlines(keepends=True)
            fin = len("".join(lineas[:int(m[1]) - 1]).encode("utf-8", "surrogateescape"))
        puro, notas, hojas, motivo = analizar_hojas(datos, fila.lugares, lados, fin=fin, epub=epub)
        leidas.append(Obra(fila, raw, ficha, salas_del_raw(raw, [ficha], salas), original, puro, notas, hojas, motivo))

    fichas_de_tronco = {}
    for o in leidas:
        if o.ficha:
            fichas_de_tronco.setdefault(tronco(o.raw), set()).add(o.ficha)
    for o in leidas:
        if o.ficha:
            clave = o.ficha
        else:
            candidatas = fichas_de_tronco.get(tronco(o.raw), set())
            clave = next(iter(candidatas)) if len(candidatas) == 1 else "tronco:" + tronco(o.raw)
        obras.setdefault(clave, []).append(o)

    def prioridad_testigo(o):
        pdf = o.original and o.original.suffix.lower() == ".pdf"
        return (not (pdf and any(h.pagina_pdf for h in o.hojas)), not pdf, o.raw)

    principales = []
    for testigos in obras.values():
        principal, *otros = sorted(testigos, key=prioridad_testigo)
        ficha = next((o.ficha for o in testigos if o.ficha), "")
        principal.otros_testigos = [o.raw for o in otros]
        principal.unidos_por_nombre = [o.raw for o in otros if not principal.ficha or o.ficha != principal.ficha]
        principal.ficha = ficha
        principal.salas = sorted({s for o in testigos for s in o.salas}
                                 | set(salas_del_raw(principal.raw, [ficha], salas)))
        principales.append(principal)

    def orden(o):
        a, b = (sum(lados[x] == lado for x in o.cuerpo_puro) for lado in ("A", "B"))
        return (not o.hojas_puente, -min(a, b), -(a + b), -o.hojas_puente, o.raw)
    return sorted(principales, key=orden)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("autores", nargs="+", help="un autor por argumento; variantes separadas por |")
    ap.add_argument("--raiz", type=Path, default=KB / "01_raw")
    ap.add_argument("--minimo", type=int, default=3, help="autores en el cuerpo para salir en la lista")
    ap.add_argument("--max", type=int, default=40)
    ap.add_argument("--muestra", type=int, default=0, metavar="N",
                    help="pasajes de los N primeros sin ficha (con --frente, de las N primeras obras del cruce)")
    ap.add_argument("--frente", nargs="+", metavar="AUTOR",
                    help="segunda escuela: los autores posicionales son la A y estos la B; salen los libros que "
                         "nombran a --minimo-lado o más de cada una, el lado más flojo primero")
    ap.add_argument("--minimo-lado", type=int, default=2)
    ap.add_argument("--memoria", type=Path, help="guardar las filas aquí y, en la próxima, mirar solo lo cambiado")
    ap.add_argument("--html", type=Path, metavar="CARPETA", help="matriz y lector estáticos del cruce")
    args = ap.parse_args()
    if args.html and not args.frente:
        ap.error("--html requiere --frente")
    autores = {a.split("|")[0]: a.split("|") for a in args.autores}
    if args.frente:
        return main_cruce(args, autores)
    if args.memoria:
        filas, mirados = radar_memorizado(args.raiz, autores, args.memoria)
        print(f"Ficheros medidos de nuevo: {mirados}")
    else:
        filas = radar(args.raiz, autores)
    fichas = fichas_por_raw()
    print(f"radar_comencion {VERSION} · raíz {args.raiz} · {len(autores)} autores · "
          f"{len(filas)} ficheros con alguno")
    for k in range(len(autores), 0, -1):
        n = sum(1 for f in filas if f.autores_cuerpo == k)
        if n:
            print(f"  {k} autores en cuerpo y notas: {n}")
    canarios = [f for f in filas if f.canario]
    print(f"  canario (tolerante < literal): {len(canarios)}" +
          ("" if not canarios else " — " + "; ".join(f"{f.ruta.name}: {f.canario}" for f in canarios[:5])))
    print()
    muestras = 0
    for f in [f for f in filas if f.autores_cuerpo >= args.minimo][:args.max]:
        try:
            rel = f.ruta.resolve().relative_to(KB).as_posix()
        except ValueError:
            rel = str(f.ruta)
        ficha = fichas.get(rel)
        print(f"{f.autores_cuerpo} en cuerpo ({f.autores_total} con la cola) | {rel} | "
              f"ficha: {', '.join(ficha) if ficha else 'no'}")
        celdas = []
        for a in autores:
            c, k, m = f.cuerpo[a], f.cola[a], f.mirar[a]
            if c or k or m:
                celdas.append(f"{a} {c}" + (f"+{k} cola" if k else "") + (f" ({m} a mirar)" if m else ""))
        print("    " + ", ".join(celdas))
        print(f"    {f.motivo}")
        if not ficha and muestras < args.muestra:
            muestras += 1
            _, epub = original_del_testigo(f.ruta)
            for hoja, quienes, pasaje in muestra(f.ruta.read_bytes(), f.lugares, epub=epub):
                print(f"      · {hoja} — {', '.join(quienes)}")
                print(f"        {pasaje}")


def main_cruce(args, lado_a_autores: dict[str, list[str]]) -> None:
    lado_b_autores = {a.split("|")[0]: a.split("|") for a in args.frente}
    autores = lado_a_autores | lado_b_autores
    lados = {a: "A" for a in lado_a_autores} | {b: "B" for b in lado_b_autores}
    if args.memoria:
        filas, mirados = radar_memorizado(args.raiz, autores, args.memoria)
    else:
        filas, mirados = radar(args.raiz, autores), None
    filas_cruce = cruce(filas, set(lado_a_autores), set(lado_b_autores), args.minimo_lado)
    fichas, salas = fichas_por_raw(), salas_de_cada_cosa()
    print(f"radar_comencion {VERSION} · cruce de dos escuelas · raíz {args.raiz}")
    print(f"  A ({len(lado_a_autores)}): {', '.join(lado_a_autores)}")
    print(f"  B ({len(lado_b_autores)}): {', '.join(lado_b_autores)}")
    print(f"  {len(filas)} ficheros con alguno; {len(filas_cruce)} con {args.minimo_lado} o más de cada lado"
          + ("" if mirados is None else f"; mirados de nuevo: {mirados}"))
    obras = enriquecer_cruce(filas_cruce, lados, fichas, salas)
    print(f"  {len(obras)} obras tras agrupar testigos; {sum(bool(o.hojas_puente) for o in obras)} con puente en cuerpo")
    print("  Orden: presencia de puente, autores del lado más débil en cuerpo, cobertura total, hojas puente.")
    print("  Recuentos por autor: cuerpo puro / notas / cola. Notas por sección final o por predominio en la hoja.")
    print()
    for puesto, obra in enumerate(obras[:args.max], 1):
        a, b = (sum(lados[x] == lado for x in obra.cuerpo_puro) for lado in ("A", "B"))
        print(f"{puesto}. A {a} · B {b} | {obra.raw} | ficha: {obra.ficha or 'no'} | "
              f"sala: {', '.join(obra.salas) or 'ninguna'} | hojas puente: {obra.hojas_puente} "
              f"(en notas: {obra.hojas_puente_notas})")
        for lado, grupo in (("A", lado_a_autores), ("B", lado_b_autores)):
            print(f"    {lado}: " + ", ".join(
                f"{x} {obra.cuerpo_puro.get(x, 0)}/{obra.notas.get(x, 0)}/{obra.fila.cola.get(x, 0)}"
                for x in grupo if obra.fila.cuerpo.get(x) or obra.fila.cola.get(x)))
        print(f"    {obra.fila.motivo} · {obra.motivo_notas}")
        if obra.otros_testigos:
            print("    Otros testigos: " + ", ".join(obra.otros_testigos))
        if obra.unidos_por_nombre:
            print("    (unidos por el nombre del fichero, sin ficha común: " + ", ".join(obra.unidos_por_nombre) + ")")
        if puesto <= args.muestra:
            for h in obra.hojas[:3]:
                print(f"      · {h.etiqueta}{' [notas]' if h.notas else ''} — {', '.join(h.autores)}")
                print(f"        {h.pasaje}")
    if args.html:
        from radar_cruce_html import generar
        generar(args.html, obras, lado_a_autores, lado_b_autores)


if __name__ == "__main__":
    main()
