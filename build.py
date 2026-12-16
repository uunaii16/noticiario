#!/usr/bin/env python3
"""Genera el noticiario diario a partir de feeds RSS.

Lee config.yaml, descarga los feeds, se queda con las noticias de las últimas
24 horas, junta las que cuentan lo mismo en varias fuentes, elige las más
relevantes de cada bloque y escribe la web en la carpeta site/.

Uso:
    python build.py                      # modo normal (descarga los feeds)
    python build.py --fixtures pruebas/  # usa XML guardados (para probar sin red)
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import html
import json
import math
import re
import shutil
import time
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

RAIZ = Path(__file__).resolve().parent
SALIDA = RAIZ / "site"
ARCHIVO = RAIZ / "archivo"  # copia permanente de cada día (se guarda en el repo)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

STOPWORDS = set(
    """
    a al algo algunas algunos ante antes aquel aquella aquellas aquellos aqui asi aun
    aunque bajo bien cada casi como con contra cual cuales cuando de del desde donde dos
    durante el ella ellas ellos en entre era eran es esa esas ese eso esos esta estan estas
    este esto estos fue fueron ha hace hacen han hasta hay la las le les lo los mas me
    mientras muy nada ni no nos nuestra nuestro o otra otras otro otros para pero poco por
    porque que quien quienes se segun ser si sin sobre son su sus tambien tan tanto te tiene
    tienen todo todos tras tu un una unas uno unos y ya yo sera seran puede pueden hoy ayer
    manana dia ano anos asegura afirma dice dicen explica pide segun tras ultima hora video
    directo claves asi
    the and for with from that this are was were has have had will would can could into
    about after over than then them they their its it's his her our your you not but
    out new says said how why what when who which more most just now
    """.split()
)


# ---------------------------------------------------------------------------
# Utilidades de texto
# ---------------------------------------------------------------------------

def sin_acentos(texto: str) -> str:
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c))


def limpiar_html(texto: str) -> str:
    texto = re.sub(r"<[^>]+>", " ", texto or "")
    texto = html.unescape(texto)
    return re.sub(r"\s+", " ", texto).strip()


def tokens(texto: str) -> list[str]:
    texto = sin_acentos(texto.lower())
    palabras = re.findall(r"[a-z0-9]+", texto)
    resultado = []
    for p in palabras:
        if p in STOPWORDS:
            continue
        if len(p) < 3 and not p.isdigit():
            continue
        # plural muy simple: "jueces" -> "juece", "partidos" -> "partido"
        if len(p) > 4 and p.endswith("s"):
            p = p[:-1]
        resultado.append(p)
    return resultado


def contiene_alguna(texto: str, palabras: list[str]) -> bool:
    t = " " + sin_acentos(texto.lower()) + " "
    for palabra in palabras:
        w = sin_acentos(palabra.lower())
        if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t):
            return True
    return False


def recortar(texto: str, n: int) -> str:
    if len(texto) <= n:
        return texto
    corte = texto[:n].rsplit(" ", 1)[0]
    return corte.rstrip(",.;:") + "…"


# ---------------------------------------------------------------------------
# Modelo
# ---------------------------------------------------------------------------

@dataclass
class Noticia:
    titulo: str
    enlace: str
    fuente: str
    orden_fuente: int
    fecha: dt.datetime
    resumen: str
    oficial: bool
    toks: set[str] = field(default_factory=set)


@dataclass
class Grupo:
    noticias: list[Noticia]
    pesos: dict[str, float] = field(default_factory=dict)

    @property
    def fuentes(self) -> set[str]:
        return {n.fuente for n in self.noticias}

    @property
    def principal(self) -> Noticia:
        # la más representativa del grupo; a igualdad, la del medio que va antes en config.yaml
        return sorted(self.noticias,
                      key=lambda n: (-round(self.pesos.get(n.enlace, 0), 1), n.orden_fuente, n.fecha))[0]


# ---------------------------------------------------------------------------
# Descarga y lectura de feeds
# ---------------------------------------------------------------------------

def nombre_fixture(url: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "_", url).strip("_")[:150] + ".xml"


def descargar(url: str, fixtures: Path | None) -> bytes:
    if fixtures:
        return (fixtures / nombre_fixture(url)).read_bytes()
    ultimo_error = None
    for intento in range(3):
        try:
            r = requests.get(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                },
                timeout=25,
            )
            r.raise_for_status()
            return r.content
        except Exception as e:  # noqa: BLE001
            ultimo_error = e
            time.sleep(2 * (intento + 1))
    raise RuntimeError(str(ultimo_error))


def fecha_de(entrada) -> tuple[dt.datetime | None, bool]:
    """Devuelve (fecha en UTC, si el feed solo da el día sin hora)."""
    for clave in ("published", "updated", "created"):
        valor = entrada.get(clave + "_parsed")
        if valor:
            texto = str(entrada.get(clave, ""))
            sin_hora = not re.search(r"\d{1,2}:\d{2}", texto)
            return dt.datetime(*valor[:6], tzinfo=dt.timezone.utc), sin_hora
    return None, False


def enlace_valido(enlace: str) -> bool:
    """Solo enlaces http(s) normales (evita javascript: y similares)."""
    try:
        partes = urlsplit(enlace.strip())
    except ValueError:
        return False
    return partes.scheme in ("http", "https") and bool(partes.netloc)


def leer_fuente(fuente: dict, orden: int, ahora: dt.datetime, horas: int,
                excluir: list[str], fixtures: Path | None) -> list[Noticia]:
    contenido = descargar(fuente["url"], fixtures)
    feed = feedparser.parse(contenido)
    if not feed.entries:
        raise RuntimeError("el feed no tiene noticias" + (f" ({feed.bozo_exception})" if feed.bozo else ""))

    limite = ahora - dt.timedelta(hours=horas)
    # Algunos blogs (OpenAI, Anthropic) solo ponen el día, sin hora: les damos
    # un margen para no perder lo publicado ayer por la tarde.
    limite_sin_hora = ahora - dt.timedelta(hours=horas + 12)
    solo_si = fuente.get("solo_si_contiene")

    noticias = []
    for e in feed.entries:
        fecha, sin_hora = fecha_de(e)
        if not fecha or fecha > ahora + dt.timedelta(hours=1):
            continue
        if fecha < (limite_sin_hora if sin_hora else limite):
            continue
        titulo = limpiar_html(e.get("title", ""))
        enlace = (e.get("link") or "").strip()
        if not titulo or not enlace_valido(enlace):
            continue
        # Google News añade " - Nombre del medio" al final del título
        if "news.google.com" in fuente["url"] and " - " in titulo:
            titulo = titulo.rsplit(" - ", 1)[0].strip()
            # a veces repite el medio dos veces ("... - Real Madrid CF | Web Oficial")
            if " - " in titulo and len(titulo.rsplit(" - ", 1)[1]) < 30:
                titulo = titulo.rsplit(" - ", 1)[0].strip()
        resumen = limpiar_html(e.get("summary", ""))
        if "news.google.com" in fuente["url"]:
            resumen = ""  # el resumen de Google News solo repite el título
        texto = f"{titulo} {resumen}"
        if excluir and contiene_alguna(titulo, excluir):
            continue
        if solo_si and not contiene_alguna(texto, solo_si):
            continue
        noticias.append(Noticia(
            titulo=titulo,
            enlace=enlace,
            fuente=fuente["nombre"],
            orden_fuente=orden,
            fecha=fecha,
            resumen=recortar(resumen, 220) if resumen.lower() != titulo.lower() else "",
            oficial=bool(fuente.get("oficial")),
        ))
    return noticias


# ---------------------------------------------------------------------------
# Agrupar noticias iguales y puntuar
# ---------------------------------------------------------------------------

def preparar_tokens(noticias: list[Noticia]) -> dict[str, float]:
    """Calcula los tokens de cada noticia y el peso (IDF) de cada palabra."""
    docs = []
    for n in noticias:
        tt = set(tokens(n.titulo))
        tr = set(tokens(" ".join(n.resumen.split()[:30])))
        n.toks = tt | tr
        docs.append(tt | tr)
    total = max(len(docs), 1)
    df: dict[str, int] = {}
    for d in docs:
        for t in d:
            df[t] = df.get(t, 0) + 1
    return {t: math.log((total + 1) / (c + 0.5)) for t, c in df.items()}


def similitud(a: Noticia, b: Noticia, idf: dict[str, float]) -> float:
    ta, tb = set(tokens(a.titulo)), set(tokens(b.titulo))
    # 1) por titular
    comun_t = ta & tb
    if len(comun_t) >= 2:
        pa = sum(idf.get(t, 1) for t in ta)
        pb = sum(idf.get(t, 1) for t in tb)
        pc = sum(idf.get(t, 1) for t in comun_t)
        s_titulo = pc / max(math.sqrt(pa * pb), 1e-6)
        # con solo 2 o 3 palabras en común hace falta más parecido
        if len(comun_t) == 2:
            s_titulo *= 0.6
        elif len(comun_t) == 3:
            s_titulo *= 0.85
    else:
        s_titulo = 0.0
    # 2) por titular + inicio del resumen
    comun = a.toks & b.toks
    if len(comun) >= 4:
        pa = sum(idf.get(t, 1) for t in a.toks)
        pb = sum(idf.get(t, 1) for t in b.toks)
        pc = sum(idf.get(t, 1) for t in comun)
        s_todo = pc / max(math.sqrt(pa * pb), 1e-6)
    else:
        s_todo = 0.0
    return max(s_titulo, s_todo * 0.9)


UMBRAL_GRUPO = 0.33


def agrupar(noticias: list[Noticia]) -> tuple[list[Grupo], dict[str, float]]:
    idf = preparar_tokens(noticias)
    grupos: list[Grupo] = []
    for n in sorted(noticias, key=lambda x: x.fecha):
        mejor, mejor_s = None, 0.0
        for g in grupos:
            s = max(similitud(n, m, idf) for m in g.noticias)
            if s > mejor_s:
                mejor, mejor_s = g, s
        if mejor and mejor_s >= UMBRAL_GRUPO:
            mejor.noticias.append(n)
        else:
            grupos.append(Grupo([n]))
    # La noticia "central" de cada grupo (la más parecida al resto) da el titular.
    for g in grupos:
        if len(g.noticias) > 1:
            for n in g.noticias:
                g.pesos[n.enlace] = sum(similitud(n, m, idf) for m in g.noticias if m is not n)
    return grupos, idf


def puntuar(g: Grupo, ahora: dt.datetime, horas: int, impulso: list[str]) -> float:
    n_fuentes = len(g.fuentes)
    p = g.principal
    score = 10.0 * n_fuentes
    if n_fuentes > 1:
        score += 2.0 * math.log(len(g.noticias))
    if any(n.oficial for n in g.noticias):
        score += 6.0
    if impulso:
        texto = " ".join(n.titulo for n in g.noticias)
        hits = sum(1 for w in impulso if contiene_alguna(texto, [w]))
        score += 1.5 * min(hits, 3)
    mas_reciente = max(n.fecha for n in g.noticias)
    horas_pasadas = (ahora - mas_reciente).total_seconds() / 3600
    score += 3.0 * max(0.0, 1 - horas_pasadas / max(horas, 1))
    # titulares muy cortos o de directos/podcasts suelen aportar poco
    if len(p.titulo) < 25:
        score -= 2
    return score


# ---------------------------------------------------------------------------
# Programa principal
# ---------------------------------------------------------------------------

MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def fecha_larga(d: dt.datetime) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", type=Path, help="carpeta con XML guardados (pruebas sin red)")
    ap.add_argument("--ahora", help="fecha/hora ISO a usar como 'ahora' (pruebas)")
    args = ap.parse_args()

    config = yaml.safe_load((RAIZ / "config.yaml").read_text(encoding="utf-8"))
    tz = ZoneInfo(config.get("zona_horaria", "Europe/Madrid"))
    horas = int(config.get("horas_ventana", 24))
    por_bloque = int(config.get("titulares_por_bloque", 6))
    excluir = config.get("excluir_si_contiene", [])

    ahora = dt.datetime.fromisoformat(args.ahora) if args.ahora else dt.datetime.now(dt.timezone.utc)
    if ahora.tzinfo is None:
        ahora = ahora.replace(tzinfo=dt.timezone.utc)
    ahora_local = ahora.astimezone(tz)

    # 1) Descargar todos los feeds en paralelo
    tareas = {}
    with cf.ThreadPoolExecutor(max_workers=10) as pool:
        for bloque in config["bloques"]:
            for i, fuente in enumerate(bloque["fuentes"]):
                fut = pool.submit(leer_fuente, fuente, i, ahora, horas, excluir, args.fixtures)
                tareas[fut] = (bloque["id"], fuente)
        resultados: dict[str, list[Noticia]] = {b["id"]: [] for b in config["bloques"]}
        estado_fuentes = []
        for fut in cf.as_completed(tareas):
            bid, fuente = tareas[fut]
            try:
                ns = fut.result()
                resultados[bid].extend(ns)
                estado_fuentes.append({"bloque": bid, "fuente": fuente["nombre"], "ok": True, "n": len(ns)})
                print(f"  OK   [{bid}] {fuente['nombre']}: {len(ns)} noticias en {horas} h")
            except Exception as e:  # noqa: BLE001
                estado_fuentes.append({"bloque": bid, "fuente": fuente["nombre"], "ok": False, "error": str(e)[:200]})
                print(f"  FALLO [{bid}] {fuente['nombre']}: {e}")

    # Si no ha funcionado ninguna fuente (sin red, GitHub caído...), no se toca
    # la web: así se queda publicada la de ayer en vez de una página vacía.
    if not any(e["ok"] for e in estado_fuentes) or not any(resultados.values()):
        print("\nERROR: ninguna fuente ha dado noticias. No se genera la página.")
        sys.exit(1)

    # 2) Agrupar, puntuar y elegir
    bloques_salida = []
    enlaces_usados: dict[str, set[str]] = {}
    titulos_usados: dict[str, set[str]] = {}
    for bloque in config["bloques"]:
        bid = bloque["id"]
        noticias = resultados[bid]
        # quitar las que ya salen en otro bloque (p. ej. IA -> Tecnología)
        evitar, titulos_evitar = set(), set()
        for otro in bloque.get("evitar_repetir_de", []):
            evitar |= enlaces_usados.get(otro, set())
            titulos_evitar |= titulos_usados.get(otro, set())
        if evitar or titulos_evitar:
            noticias = [n for n in noticias
                        if n.enlace not in evitar and sin_acentos(n.titulo.lower()) not in titulos_evitar]

        grupos, idf = agrupar(noticias)
        grupos.sort(key=lambda g: puntuar(g, ahora, horas, bloque.get("impulso", [])), reverse=True)
        elegidos = grupos[:por_bloque]

        usados, usados_t = set(), set()
        entradas = []
        for g in elegidos:
            p = g.principal
            # un enlace por medio (el más parecido al titular), ordenados como en config.yaml
            por_fuente: dict[str, Noticia] = {}
            for n in sorted(g.noticias, key=lambda x: (x.orden_fuente,
                                                       -(1.0 if x is p else similitud(x, p, idf)))):
                por_fuente.setdefault(n.fuente, n)
            for n in g.noticias:
                usados.add(n.enlace)
                usados_t.add(sin_acentos(n.titulo.lower()))
            primera = p.fecha.astimezone(tz)
            entradas.append({
                "titulo": p.titulo,
                "enlace": p.enlace,
                "resumen": p.resumen,
                "hora": primera.strftime("%H:%M"),
                "ayer": primera.date() != ahora_local.date(),
                "enlaces": [{"fuente": f, "enlace": n.enlace, "titulo": n.titulo}
                            for f, n in por_fuente.items()],
            })
        enlaces_usados[bid] = usados
        titulos_usados[bid] = usados_t
        fallos = [e["fuente"] for e in estado_fuentes if e["bloque"] == bid and not e["ok"]]
        bloques_salida.append({
            "id": bid,
            "titulo": bloque["titulo"],
            "icono": bloque.get("icono", ""),
            "entradas": entradas,
            "total": len(noticias),
            "fallos": fallos,
        })

    # 3) Escribir la web
    env = Environment(loader=FileSystemLoader(RAIZ / "templates"),
                      autoescape=select_autoescape(["html", "j2"]))
    plantilla = env.get_template("index.html.j2")

    if SALIDA.exists():
        shutil.rmtree(SALIDA)
    (SALIDA / "archivo").mkdir(parents=True)
    ARCHIVO.mkdir(exist_ok=True)

    clave_dia = ahora_local.strftime("%Y-%m-%d")
    comun = {
        "fecha": fecha_larga(ahora_local),
        "hora": ahora_local.strftime("%H:%M"),
        "bloques": bloques_salida,
        "fuentes": estado_fuentes,
        "horas": horas,
    }
    (SALIDA / "index.html").write_text(plantilla.render(**comun, raiz="./", es_archivo=False), encoding="utf-8")
    pagina_dia = plantilla.render(**comun, raiz="../", es_archivo=True)
    (ARCHIVO / f"{clave_dia}.html").write_text(pagina_dia, encoding="utf-8")

    # copiar la hemeroteca y hacer su índice
    dias = sorted((p.stem for p in ARCHIVO.glob("????-??-??.html")), reverse=True)
    for d in dias:
        shutil.copy(ARCHIVO / f"{d}.html", SALIDA / "archivo" / f"{d}.html")
    lista = []
    for d in dias:
        f = dt.date.fromisoformat(d)
        lista.append({"dia": d, "texto": fecha_larga(dt.datetime(f.year, f.month, f.day))})
    (SALIDA / "archivo" / "index.html").write_text(
        env.get_template("archivo.html.j2").render(dias=lista), encoding="utf-8")
    (SALIDA / "estado.json").write_text(json.dumps({
        "generado": ahora.isoformat(), "fuentes": estado_fuentes}, ensure_ascii=False, indent=1),
        encoding="utf-8")
    (SALIDA / ".nojekyll").write_text("")

    ok = sum(1 for e in estado_fuentes if e["ok"])
    print(f"\nListo: {ok}/{len(estado_fuentes)} fuentes OK. Página en {SALIDA / 'index.html'}")


if __name__ == "__main__":
    main()
