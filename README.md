# Noticiario

Resumen diario de noticias en 5 bloques (IA, Tecnología, Política de España,
Real Madrid y Lo más importante del día). Se regenera solo cada mañana a las
7:00 (hora de Madrid), con actualizaciones a las 14:00 y 20:00, y se publica gratis en GitHub Pages.

## Cómo funciona

1. `build.py` descarga todos los feeds RSS de `config.yaml`.
2. Se queda con las noticias de las últimas 24 horas (48 en IA) y quita ofertas y publicidad.
3. Junta las noticias que cuentan lo mismo en varios medios (compara las palabras
   del titular y del inicio del resumen) y deja un enlace por medio.
4. Ordena por relevancia: cuantos más medios la publican, más arriba. Suman
   también los blogs oficiales (OpenAI, Google, Anthropic, realmadrid.com),
   las palabras de "novedad" de cada bloque y lo reciente que es.
   En IA, además, se usa Google News (en inglés y en español) para saber cuántos
   medios cuentan cada noticia, y se detecta el "tema del momento": una palabra
   poco habitual (p. ej. el nombre de un modelo nuevo) que aparece en titulares
   de muchos medios distintos sube todas las noticias que la mencionan, y solo
   sale un titular por tema para que no se repita.
5. Quita las noticias que ya salieron en la web los 7 días anteriores (por enlace
   y por titular; la lista está en `archivo/vistas.json`), así cada edición trae
   noticias nuevas. Si un tema sigue, solo entran los artículos nuevos sobre él.
6. Traduce al español los titulares y resúmenes de las fuentes en inglés con
   OPUS-MT, un traductor libre que corre en la propia máquina de GitHub (gratis,
   sin APIs ni límites). Al pasar el ratón por un titular traducido se ve el original.
   Si el traductor falla, esas noticias salen en inglés y la web se genera igual.
7. Escribe la web en `site/` y guarda una copia del día en `archivo/`.

## Archivos

| Archivo | Para qué sirve |
|---|---|
| `config.yaml` | Fuentes, bloques, nº de titulares, palabras clave. **Lo que más vas a tocar.** |
| `build.py` | El programa que lo hace todo. |
| `templates/` | Diseño de la página (HTML y CSS). |
| `.github/workflows/noticiario.yml` | La tarea programada de cada mañana. |
| `archivo/` | Una página por día (hemeroteca). Se rellena sola. |

## Probarlo en tu ordenador (opcional)

```bash
pip install -r requirements.txt
python build.py
# abre site/index.html en el navegador
```

## Cambiar cosas

- **Añadir o quitar una fuente:** edita `config.yaml` en GitHub (icono del lápiz) y guarda.
- **Más o menos titulares:** cambia `titulares_por_bloque`.
- **Lanzarlo ya, sin esperar a mañana:** pestaña *Actions* → *Noticiario diario* → *Run workflow*.
- **Ver si alguna fuente ha fallado:** al final de la página, "Estado de las fuentes".

## Notas

- GitHub a veces retrasa o se salta tareas programadas. Por eso la tarea se lanza
  cada 20 minutos entre las 5 y las 10 de la mañana (hora de Madrid) y solo la
  primera publica; si alguna se pierde, la siguiente la cubre.
- Si un día no funciona ninguna fuente, la web no se toca (se queda la del día
  anterior) y GitHub te avisa por correo de que la tarea ha fallado.
- GitHub desactiva las tareas programadas de repos sin actividad en 60 días. Como
  cada día se guarda la página en `archivo/`, el repo siempre tiene actividad.
- Fuentes sin RSS propio y su sustituto:
  - Anthropic → feed de la comunidad que copia anthropic.com/news.
  - RTVE, EFE y realmadrid.com → Google News filtrado a esa web (los enlaces pasan por news.google.com).
  - Relevo → feed general filtrado por palabras del Madrid (su feed del Madrid lleva parado desde 2025).
