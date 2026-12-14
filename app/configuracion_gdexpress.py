"""Conexión GDExpress administrada en el servidor, sin guardar la URL en Git."""
from __future__ import annotations

import json
import os
import tempfile

from app import configuracion_sii
from app.config import settings
from app.gdexpress import GDExpressError, validar_url


def _archivo():
    return configuracion_sii.DIRECTORIO_SECRETOS / "gdexpress_conexion.json"


def obtener() -> dict:
    """La configuración guardada por el administrador prevalece sobre .env."""
    try:
        datos = json.loads(_archivo().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {
            "url": settings.gdexpress_base_url or "",
            "permitir_http": settings.gdexpress_permitir_http,
            "origen": "servidor",
        }
    except (OSError, ValueError) as exc:
        raise GDExpressError("No se pudo leer la conexión GDExpress guardada.") from exc
    if not isinstance(datos, dict) or not isinstance(datos.get("url"), str) or not isinstance(
        datos.get("permitir_http"), bool
    ):
        raise GDExpressError("La conexión GDExpress guardada no es válida.")
    return {"url": datos["url"], "permitir_http": datos["permitir_http"], "origen": "administracion"}


def guardar(url: str, permitir_http: bool) -> dict:
    """Persiste el destino en el volumen privado; no hace llamadas externas."""
    limpia = validar_url(url, permitir_http=permitir_http)
    directorio = configuracion_sii.DIRECTORIO_SECRETOS
    directorio.mkdir(parents=True, exist_ok=True)
    descriptor, temporal = tempfile.mkstemp(prefix="gdexpress-conexion-", suffix=".json", dir=directorio)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as archivo:
            json.dump({"url": limpia, "permitir_http": permitir_http}, archivo)
        os.replace(temporal, _archivo())
    except Exception:
        if os.path.exists(temporal):
            os.unlink(temporal)
        raise
    return obtener()
