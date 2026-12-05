# radares-datos

Datos de carreteras de Cataluña (geometría y límites de velocidad) para la app personal RadarAlert.

Cada lunes, un trabajo de GitHub Actions descarga el extracto de Cataluña de Geofabrik,
lo convierte a un formato compacto (`roads.bin`) y lo publica en la release `data-latest`,
junto con `meta.json` (versión y tamaño).

Datos: © colaboradores de OpenStreetMap, licencia ODbL (https://www.openstreetmap.org/copyright).

Además genera `radars.json` con los radares fijos: los del Servei Català de Trànsit (datos abiertos,
dataset `re3y-fftf`) más los etiquetados en OpenStreetMap que no estén ya en el listado del SCT.
