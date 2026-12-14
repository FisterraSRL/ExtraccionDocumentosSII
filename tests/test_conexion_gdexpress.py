"""La URL de GDExpress se administra sin editar variables del VPS ni exponer claves."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from fastapi import HTTPException, Response

from app import auth, configuracion_gdexpress, configuracion_sii
from app.gdexpress import GDExpressError
from app.main import ConexionGDExpress, app, guardar_conexion_gdexpress
from app.routers import documents


def test_conexion_privada_se_usa_en_el_cliente_sin_consultar_la_red():
    with TemporaryDirectory() as temporal, patch.object(
        configuracion_sii, "DIRECTORIO_SECRETOS", Path(temporal)
    ):
        url = "http://gdexpress.example.test/api/Core.svc/core"
        with pytest.raises(GDExpressError, match="HTTP"):
            configuracion_gdexpress.guardar(url, False)
        guardada = configuracion_gdexpress.guardar(url, True)
        assert guardada == {"url": url, "permitir_http": True, "origen": "administracion"}
        with patch.object(configuracion_sii, "authkey_gdexpress_para_empresa",
                          return_value="CLAVE_FICTICIA"):
            cliente = documents._cliente_gdexpress("perfil-ficticio", "11111111-1")
        try:
            assert cliente.base_url == url
        finally:
            cliente.close()
        assert configuracion_gdexpress.obtener() == guardada


def test_edicion_de_conexion_exige_administrador_y_no_acepta_http_sin_tilde():
    for ruta in ("/api/configuracion/gdexpress",):
        for metodo in ("GET", "PUT"):
            endpoint = next(r for r in app.routes if getattr(r, "path", None) == ruta
                            and metodo in getattr(r, "methods", set()))
            assert any(dep.call is auth.requiere_administrador_gestion
                       for dep in endpoint.dependant.dependencies)
    with TemporaryDirectory() as temporal, patch.object(
        configuracion_sii, "DIRECTORIO_SECRETOS", Path(temporal)
    ):
        with pytest.raises(HTTPException) as error:
            guardar_conexion_gdexpress(ConexionGDExpress(
                url="http://gdexpress.example.test/api/Core.svc/core", permitir_http=False,
            ), Response())
        assert getattr(error.value, "status_code", None) == 422
        assert not (Path(temporal) / "gdexpress_conexion.json").exists()
