"""Matriz estática del cruce. Las rutas servidas son relativas al índice, también en file://."""
import json
import re
import shutil
from pathlib import Path

from consulta_sala import _enlazar_en_radar
from radar_comencion import COLA_DESCARGA
from sala import KB, titulo


def nombre_legible(ficha_texto, ficha, ruta):
    """Usa el título de la ficha o, en su defecto, el nombre legible del fichero."""
    reserva = COLA_DESCARGA.sub("", Path(ficha or ruta).stem)
    reserva = re.sub(r"[-_]+", " ", reserva).removesuffix(" pdf").removesuffix(" epub")
    return titulo(ficha_texto, reserva).strip().replace("*", "")


def _archivo(origen, carpeta, salida, nombre):
    destino = salida / carpeta / nombre
    _enlazar_en_radar(origen, destino)
    return destino.relative_to(salida).as_posix()


def generar(salida, obras, lado_a, lado_b):
    salida = Path(salida)
    salida.mkdir(parents=True, exist_ok=True)
    fichero_datos = salida / "datos.js"
    antiguos = set()
    if fichero_datos.exists():
        anterior = fichero_datos.read_text(encoding="utf-8")
        if anterior.startswith("window.CRUCE = "):
            for libro in json.loads(anterior.removeprefix("window.CRUCE = ").rstrip(";\n"))["libros"]:
                antiguos.update(p for p in (libro["capa"], libro["pdf"])
                                if re.fullmatch(r"(?:capas/\d+\.md|pdf/\d+\.pdf)", p))
    libros = []
    for n, obra in enumerate(obras, 1):
        ruta = obra.fila.ruta
        ficha = (KB / "02_wiki/fuentes" / obra.ficha).read_text(encoding="utf-8-sig") if obra.ficha else ""
        nombre = nombre_legible(ficha, obra.ficha, ruta)
        leido = re.search(r"(?im)^## Lo leído\b[^\n]*\n(.*?)(?=^## |\Z)", ficha, re.S)
        extracto = leido[1].strip() if leido else ""
        if len(extracto) > 900:
            extracto = extracto[:900].rsplit(" ", 1)[0] + "…"
        capa = _archivo(ruta, "capas", salida, f"{n}.md")
        pdf = ""
        if obra.original and obra.original.suffix.lower() == ".pdf":
            pdf = _archivo(obra.original, "pdf", salida, f"{n}.pdf")
        hojas = []
        elegidas = set()
        for idx, h in enumerate(obra.hojas):
            if not h.notas and h.puente:
                elegidas.add(idx)
        # Asegura pasajes de cuerpo tambien al pinchar una celda cuyo autor no cae en ninguna hoja puente.
        por_autor_cuerpo = {}
        for idx, h in enumerate(obra.hojas):
            if h.notas or h.puente:
                continue
            necesita = False
            for x in h.autores:
                if por_autor_cuerpo.get(x, 0) < 2:
                    necesita = True
            if necesita:
                elegidas.add(idx)
                for x in h.autores:
                    por_autor_cuerpo[x] = por_autor_cuerpo.get(x, 0) + 1
        notas_vistas = 0
        for idx, h in enumerate(obra.hojas):
            if h.notas and notas_vistas < 12:
                elegidas.add(idx)
                notas_vistas += 1
        for idx in sorted(elegidas):
            h = obra.hojas[idx]
            hojas.append(dict(etiqueta=h.etiqueta, autores=h.autores, pasaje=h.pasaje, notas=h.notas,
                              por_autor=h.por_autor, puente=h.puente,
                              enlace=f"{pdf}#page={h.pagina_pdf}" if pdf and h.pagina_pdf else ""))
        libros.append(dict(titulo=nombre, raw=obra.raw, ficha=obra.ficha, salas=obra.salas,
                           leido=extracto, tiene_leido=bool(leido), pdf=pdf, capa=capa,
                           otros=obra.otros_testigos, por_nombre=obra.unidos_por_nombre, cuerpo=obra.cuerpo_puro, notas=obra.notas, cola=obra.fila.cola,
                           corte=obra.fila.motivo, corte_notas=obra.motivo_notas, puentes=obra.hojas_puente,
                           puentes_notas=obra.hojas_puente_notas, hojas=hojas,
                           manual=bool(re.search(r"\b(?:manual(?:es)?|handbooks?)\b", nombre, re.I)
                                       or re.search(r"(?:^|[-_])(?:manual|handbook)(?:[-_]|$)", ruta.stem, re.I))))
    datos = {"a": lado_a, "b": lado_b, "libros": libros}
    fichero_datos.write_text("window.CRUCE = " + json.dumps(datos, ensure_ascii=False) + ";\n", encoding="utf-8")
    activos = {p for libro in libros for p in (libro["capa"], libro["pdf"])}
    for alias in antiguos - activos:
        (salida / alias).unlink(missing_ok=True)
    shutil.copyfile(Path(__file__).with_suffix(".html"), salida / "index.html")

