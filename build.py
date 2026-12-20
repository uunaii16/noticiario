#!/usr/bin/env python3
"""Genera el noticiario diario a partir de feeds RSS.

Lee config.yaml, descarga los feeds, se queda con las noticias de las últimas
24 horas (o las que diga cada bloque), junta las que cuentan lo mismo en varias fuentes, elige las más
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
VISTAS = ARCHIVO / "vistas.json"  # enlaces y titulares ya publicados en días anteriores
DIAS_RECUERDO = 7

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


def clave_titulo(titulo: str) -> str:
    return " ".join(tokens(titulo))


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
    idioma: str = "es"
    agregado: bool = False  # viene de Google News (su fecha no siempre es fiable)
    titulo_original: str = ""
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
    # Google News a veces da 503/429 a las máquinas de GitHub durante un rato:
    # se reintenta varias veces esperando cada vez más (hasta ~2 minutos en total).
    for intento in range(5):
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
            time.sleep(5 * 2 ** intento)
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
    # Google News a veces "redescubre" de golpe artículos viejos de un medio y les
    # pone fecha de hoy. Si un medio tiene muchísimas entradas en el feed, se ignora.
    rafaga = set()
    if fuente.get("agregador"):
        cuenta: dict[str, int] = {}
        for e in feed.entries:
            m = (e.get("source") or {}).get("title") or ""
            cuenta[m] = cuenta.get(m, 0) + 1
        maximo = int(fuente.get("max_por_medio", 8))
        rafaga = {m for m, c in cuenta.items() if c >= maximo}
        if rafaga:
            print(f"  Aviso [{fuente['nombre']}]: se ignoran por ráfaga sospechosa: {', '.join(sorted(rafaga))}")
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
        # restos de la web que se cuelan en el titular
        titulo = re.sub(r"^(art[ií]culo siguiente|next article|read more)\s*:?\s*", "", titulo, flags=re.I)
        resumen = limpiar_html(e.get("summary", ""))
        if "news.google.com" in fuente["url"]:
            resumen = ""  # el resumen de Google News solo repite el título
        texto = f"{titulo} {resumen}"
        if excluir and contiene_alguna(titulo, excluir):
            continue
        if solo_si and not contiene_alguna(texto, solo_si):
            continue
        nombre = fuente["nombre"]
        if fuente.get("agregador"):
            # Google News junta muchos medios: cada noticia cuenta como de su medio
            # real, así una noticia contada por 8 medios sube por encima del resto.
            medio = (e.get("source") or {}).get("title") or ""
            # nombres de medio que son una URL suelen ser webs de copia automática
            if not medio or medio.lower().startswith("http"):
                continue
            if any(contiene_alguna(medio, [x]) for x in fuente.get("excluir_medios", [])):
                continue
            if medio in rafaga:
                continue
            nombre = medio
        noticias.append(Noticia(
            titulo=titulo,
            enlace=enlace,
            fuente=nombre,
            orden_fuente=orden,
            fecha=fecha,
            resumen=recortar(resumen, 220) if resumen.lower() != titulo.lower() else "",
            oficial=bool(fuente.get("oficial")),
            idioma=fuente.get("idioma", "es"),
            agregado=bool(fuente.get("agregador")),
        ))
    return noticias


# ---------------------------------------------------------------------------
# Traducción al español (modelo libre que se ejecuta en el propio ordenador)
# ---------------------------------------------------------------------------

ARCHIVOS_MODELO = ["model.bin", "config.json", "shared_vocabulary.json", "source.spm", "target.spm"]


def preparar_modelo(conf: dict) -> Path:
    """Descarga el modelo de traducción la primera vez (luego GitHub lo guarda en caché)."""
    carpeta = RAIZ / conf.get("carpeta", ".modelos/en-es")
    if all((carpeta / f).exists() for f in ARCHIVOS_MODELO):
        return carpeta
    carpeta.mkdir(parents=True, exist_ok=True)
    base = f"https://huggingface.co/{conf['modelo']}/resolve/{conf['revision']}/"
    for f in ARCHIVOS_MODELO:
        print(f"  Descargando modelo de traducción: {f}")
        with requests.get(base + f, stream=True, timeout=120) as r:
            r.raise_for_status()
            tmp = carpeta / (f + ".part")
            with open(tmp, "wb") as fh:
                for trozo in r.iter_content(1 << 20):
                    fh.write(trozo)
            tmp.rename(carpeta / f)
    return carpeta


def corregir(texto: str, correcciones: dict[str, str]) -> str:
    """Arregla fallos típicos del traductor (nombres de marcas traducidos, etc.)."""
    # el traductor a veces se inventa un "Artículo siguiente" al principio
    texto = re.sub(r"^(art[ií]culo siguiente|siguiente art[ií]culo)\s*:?\s*", "", texto, flags=re.I)
    for mal, bien in correcciones.items():
        texto = re.sub(r"(?<!\w)" + re.escape(mal) + r"(?!\w)", bien, texto)
    return texto


def traducir_noticias(noticias: list[Noticia], conf: dict) -> None:
    """Traduce al español los titulares y resúmenes de las fuentes en inglés.

    Usa OPUS-MT (Universidad de Helsinki), un modelo de traducción libre y
    gratuito que corre en la máquina de GitHub: sin APIs ni límites. Si algo
    falla, las noticias se quedan en inglés y la web se genera igual.
    """
    pendientes = [n for n in noticias if n.idioma == "en"]
    if not pendientes:
        return
    try:
        import ctranslate2
        import sentencepiece as spm

        carpeta = preparar_modelo(conf)
        t0 = time.time()
        traductor = ctranslate2.Translator(str(carpeta), device="cpu", compute_type="int8")
        sp_origen = spm.SentencePieceProcessor(model_file=str(carpeta / "source.spm"))
        sp_destino = spm.SentencePieceProcessor(model_file=str(carpeta / "target.spm"))

        textos = sorted({n.titulo for n in pendientes} | {n.resumen for n in pendientes if n.resumen})
        entrada = [sp_origen.encode(t, out_type=str)[:200] + ["</s>"] for t in textos]
        salida = traductor.translate_batch(entrada, beam_size=4, max_batch_size=32)
        traducido = {t: corregir(sp_destino.decode(r.hypotheses[0]).strip(), conf.get("correcciones", {}))
                     for t, r in zip(textos, salida)}
        for n in pendientes:
            n.titulo_original = n.titulo
            n.titulo = traducido.get(n.titulo) or n.titulo
            if n.resumen:
                n.resumen = traducido.get(n.resumen) or n.resumen
        print(f"  Traducidos {len(textos)} textos del inglés en {time.time() - t0:.0f} s")
    except Exception as e:  # noqa: BLE001
        print(f"  AVISO: no se pudo traducir ({e}). Las noticias en inglés se quedan en inglés.")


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
            sims = [similitud(n, m, idf) for m in g.noticias]
            s = max(sims)
            # en grupos grandes, además de parecerse a una, tiene que parecerse al
            # grupo en conjunto (evita que se cuelen noticias de otro tema en cadena)
            if len(sims) >= 3 and sum(sims) / len(sims) < UMBRAL_GRUPO * 0.5:
                s = 0.0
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


def tokens_tema(texto: str, equivalencias: dict[str, str]) -> set[str]:
    """Tokens del titular, pasando palabras en español a su equivalente en inglés."""
    eq = {tokens(k)[0]: tokens(v)[0] for k, v in equivalencias.items() if tokens(k) and tokens(v)}
    return {eq.get(t, t) for t in tokens(texto)}


def temas_calientes(noticias: list[Noticia], fondo: dict[str, int], total_fondo: int,
                    equivalencias: dict[str, str], genericas: list[str], minimo: int) -> dict[str, int]:
    """Palabras poco habituales que aparecen en titulares de muchos medios distintos.

    Sirve para detectar el tema del momento (p. ej. el nombre de un modelo nuevo)
    aunque cada medio lo cuente con un titular distinto y no se agrupen.
    Devuelve {palabra: nº de medios}.
    """
    genericas_t = {t for w in genericas for t in tokens(w)}
    medios: dict[str, set[str]] = {}
    for n in noticias:
        for t in tokens_tema(n.titulo, equivalencias):
            if t.isdigit() or t in genericas_t or len(t) < 4:
                continue
            medios.setdefault(t, set()).add(n.fuente)
    resultado = {}
    for t, ms in medios.items():
        # si la palabra sale en más del 3 % de todos los titulares del día
        # (de todos los bloques), es demasiado común para ser "un tema"
        if len(ms) >= minimo and fondo.get(t, 0) <= 0.03 * total_fondo:
            resultado[t] = len(ms)
    return resultado


def tema_ya_publicado(g: Grupo, previos: list[Noticia], idf: dict[str, float]) -> bool:
    """True si el grupo cuenta lo mismo que un titular publicado otro día."""
    for n in g.noticias:
        tn = set(tokens(n.titulo))
        for p in previos:
            if len(tn & p.toks) >= 3 and similitud(n, p, idf) >= 0.45:
                return True
    return False


def puntuar(g: Grupo, ahora: dt.datetime, horas: int, impulso: list[str],
            calientes: dict[str, int] | None = None, extra_oficial: float = 6.0,
            equivalencias: dict[str, str] | None = None) -> float:
    n_fuentes = len(g.fuentes)
    p = g.principal
    score = 10.0 * n_fuentes
    if n_fuentes > 1:
        score += 2.0 * math.log(len(g.noticias))
    if any(n.oficial for n in g.noticias):
        score += extra_oficial
    if calientes:
        tt = {t for n in g.noticias for t in tokens_tema(n.titulo, equivalencias or {})}
        mejor = max((calientes[t] for t in tt if t in calientes), default=0)
        score += 3.0 * min(mejor, 8)
    if impulso:
        texto = " ".join(n.titulo for n in g.noticias)
        hits = sum(1 for w in impulso if contiene_alguna(texto, [w]))
        score += 1.5 * min(hits, 3)
    mas_reciente = max(n.fecha for n in g.noticias)
    horas_pasadas = (ahora - mas_reciente).total_seconds() / 3600
    # lo más reciente sube bastante: una noticia de hace 1 h vale como un medio más
    # que una de hace 24 h
    score += 12.0 * max(0.0, 1 - horas_pasadas / max(horas, 1))
    # con ventanas de más de un día, lo de ayer tiene que ser bastante más gordo
    if horas_pasadas > 24:
        score -= 8.0 * (horas_pasadas - 24) / 24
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


def dia_relativo(d: dt.date, hoy: dt.date) -> str:
    dias = (hoy - d).days
    if dias <= 0:
        return ""
    if dias == 1:
        return "ayer"
    return f"{DIAS[d.weekday()]} {d.day}"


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
            horas_b = int(bloque.get("horas_ventana", horas))
            for i, fuente in enumerate(bloque["fuentes"]):
                fut = pool.submit(leer_fuente, fuente, i, ahora, horas_b, excluir, args.fixtures)
                tareas[fut] = (bloque["id"], fuente)
        resultados: dict[str, list[Noticia]] = {b["id"]: [] for b in config["bloques"]}
        estado_fuentes = []
        for fut in cf.as_completed(tareas):
            bid, fuente = tareas[fut]
            try:
                ns = fut.result()
                resultados[bid].extend(ns)
                estado_fuentes.append({"bloque": bid, "fuente": fuente["nombre"], "ok": True, "n": len(ns)})
                print(f"  OK   [{bid}] {fuente['nombre']}: {len(ns)} noticias")
            except Exception as e:  # noqa: BLE001
                estado_fuentes.append({"bloque": bid, "fuente": fuente["nombre"], "ok": False, "error": str(e)[:200]})
                print(f"  FALLO [{bid}] {fuente['nombre']}: {e}")

    # Si no ha funcionado ninguna fuente (sin red, GitHub caído...), no se toca
    # la web: así se queda publicada la de ayer en vez de una página vacía.
    if not any(e["ok"] for e in estado_fuentes) or not any(resultados.values()):
        print("\nERROR: ninguna fuente ha dado noticias. No se genera la página.")
        sys.exit(1)

    # 1b) Quitar lo que ya salió en la web otro día: cada edición, noticias nuevas.
    #     (Las de hoy no cuentan, para que relanzarlo el mismo día dé lo mismo.)
    hoy = ahora_local.strftime("%Y-%m-%d")
    try:
        vistas = json.loads(VISTAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        vistas = {}
    limite_dias = (ahora_local.date() - dt.timedelta(days=DIAS_RECUERDO)).isoformat()
    vistas = {d: v for d, v in vistas.items() if limite_dias <= d < hoy}
    ya_enlaces = {e for v in vistas.values() for e in v.get("enlaces", [])}
    ya_titulos = {t for v in vistas.values() for t in v.get("titulos", [])}
    quitadas = 0
    for bid in resultados:
        antes = len(resultados[bid])
        resultados[bid] = [n for n in resultados[bid]
                           if n.enlace not in ya_enlaces and clave_titulo(n.titulo) not in ya_titulos]
        quitadas += antes - len(resultados[bid])
    if vistas:
        print(f"  Quitadas {quitadas} noticias que ya salieron en días anteriores")

    # Titulares que se publicaron en días anteriores (se leen de las páginas del archivo)
    titulares_previos: list[Noticia] = []
    for i in range(1, DIAS_RECUERDO + 1):
        d = (ahora_local.date() - dt.timedelta(days=i)).isoformat()
        pagina = ARCHIVO / f"{d}.html"
        if not pagina.exists():
            continue
        texto = pagina.read_text(encoding="utf-8")
        for t in re.findall(r'class="titular"[^>]*>(.*?)</a>', texto, re.S):
            t = html.unescape(t).strip()
            titulares_previos.append(Noticia(t, "", "", 0, ahora, "", False, toks=set(tokens(t))))
    if titulares_previos:
        print(f"  {len(titulares_previos)} titulares de días anteriores para no repetir temas")


    # 2) Traducir lo que está en inglés (antes de agrupar, así una noticia en
    #    inglés y la misma en español se reconocen como la misma)
    if config.get("traduccion"):
        traducir_noticias([n for ns in resultados.values() for n in ns], config["traduccion"])

    # 3) Agrupar, puntuar y elegir
    # Frecuencia de cada palabra en todos los titulares del día (para los temas calientes)
    fondo: dict[str, int] = {}
    todas = [n for ns in resultados.values() for n in ns]
    for n in todas:
        for t in set(tokens(n.titulo)):
            fondo[t] = fondo.get(t, 0) + 1
    bloques_salida = []
    publicadas_hoy: dict[str, set[str]] = {"enlaces": set(), "titulos": set()}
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

        horas_b = int(bloque.get("horas_ventana", horas))
        calientes = {}
        equivalencias = bloque.get("equivalencias", {})
        if bloque.get("temas_calientes"):
            calientes = temas_calientes(noticias, fondo, len(todas), equivalencias,
                                        bloque.get("palabras_genericas", []),
                                        int(bloque.get("temas_minimo_medios", 3)))
            if calientes:
                print(f"  Temas del momento [{bid}]: " + ", ".join(
                    f"{t} ({c})" for t, c in sorted(calientes.items(), key=lambda x: -x[1])[:10]))
        grupos, idf = agrupar(noticias)
        # Una noticia que solo trae Google News, de un solo medio, no se publica:
        # su fecha puede ser la de cuando Google la vio, no la del artículo.
        grupos = [g for g in grupos if not (len(g.fuentes) == 1 and all(n.agregado for n in g.noticias))]
        # Si el tema ya salió otro día (aunque sea con artículos nuevos), fuera.
        if titulares_previos:
            grupos = [g for g in grupos if not tema_ya_publicado(g, titulares_previos, idf)]
        puntos = {id(g): puntuar(g, ahora, horas_b, bloque.get("impulso", []), calientes,
                                 float(bloque.get("extra_oficial", 6)), equivalencias)
                  for g in grupos}
        grupos.sort(key=lambda g: puntos[id(g)], reverse=True)
        # Un solo titular por tema del momento (dos si es un tema pequeño), para
        # que no se coma el bloque ni salga repetido en inglés y en español.
        elegidos, por_tema = [], {}
        for g in grupos:
            tt = {t for n in g.noticias for t in tokens_tema(n.titulo, equivalencias)} & calientes.keys()
            if tt:
                # el tema de la noticia es su palabra caliente más fuerte
                t = max(tt, key=lambda x: (calientes[x], x))
                if por_tema.get(t, 0) >= (1 if calientes[t] >= 5 else 2):
                    continue
                por_tema[t] = por_tema.get(t, 0) + 1
            elegidos.append(g)
            if len(elegidos) == por_bloque:
                break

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
                "titulo_original": p.titulo_original,
                "enlace": p.enlace,
                "resumen": p.resumen,
                "hora": primera.strftime("%H:%M"),
                "dia": dia_relativo(primera.date(), ahora_local.date()),
                "enlaces": [{"fuente": f, "enlace": n.enlace, "titulo": n.titulo_original or n.titulo}
                            for f, n in por_fuente.items()],
            })
        for g in elegidos:
            for n in g.noticias:
                publicadas_hoy["enlaces"].add(n.enlace)
                publicadas_hoy["titulos"].add(clave_titulo(n.titulo_original or n.titulo))
        enlaces_usados[bid] = usados
        titulos_usados[bid] = usados_t
        fallos = [e["fuente"] for e in estado_fuentes if e["bloque"] == bid and not e["ok"]]
        bloques_salida.append({
            "id": bid,
            "titulo": bloque["titulo"],
            "icono": bloque.get("icono", ""),
            "entradas": entradas,
            "total": len(noticias),
            "horas": horas_b,
            "fallos": fallos,
        })

    # 4) Escribir la web
    env = Environment(loader=FileSystemLoader(RAIZ / "templates"),
                      autoescape=select_autoescape(["html", "j2"]))
    plantilla = env.get_template("index.html.j2")

    if SALIDA.exists():
        shutil.rmtree(SALIDA)
    (SALIDA / "archivo").mkdir(parents=True)
    ARCHIVO.mkdir(exist_ok=True)

    clave_dia = ahora_local.strftime("%Y-%m-%d")
    vistas[clave_dia] = {k: sorted(v) for k, v in publicadas_hoy.items()}
    VISTAS.write_text(json.dumps(vistas, ensure_ascii=False, indent=0), encoding="utf-8")
    comun = {
        "generado": ahora.isoformat(),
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
