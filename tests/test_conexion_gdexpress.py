"""Aísla la URL y la AuthKey por certificado y empresa, incluso al migrar."""
import json

import pytest

from app import configuracion_sii
from app.gdexpress import GDExpressError
from app.routers import documents


def test_conexion_por_empresa_no_mezcla_destinos_ni_credenciales(tmp_path, monkeypatch):
    archivo = tmp_path / "sii_certificados.json"
    anterior = tmp_path / "gdexpress_conexion.json"
    url_heredada = "http://gdexpress.example.test/core"
    anterior.write_text(json.dumps({"url": url_heredada, "permitir_http": True}))
    archivo.write_text(json.dumps({"activo": "perfil", "perfiles": {
        "perfil": {"gdexpress_empresas": {
            "11111111-1": {"usa_gdexpress": True, "auth_key": "clave-primera"},
        }},
        "otro": {"nombre": "Certificado alternativo"},
    }}))
    monkeypatch.setattr(configuracion_sii, "DIRECTORIO_SECRETOS", tmp_path)
    monkeypatch.setattr(configuracion_sii, "ARCHIVO_PERFILES", archivo)

    assert configuracion_sii.estado_gdexpress("perfil", incluir_conexion=True)[
        "11111111-1"]["url"] == url_heredada
    with pytest.raises(GDExpressError, match="URL base"):
        configuracion_sii.guardar_gdexpress("perfil", "22222222-2", True, "clave-segunda")
    with pytest.raises(GDExpressError, match="HTTP"):
        configuracion_sii.guardar_gdexpress(
            "perfil", "22222222-2", True, "clave-segunda", url=url_heredada, permitir_http=False,
        )

    url_nueva = "https://otro-gdexpress.example.test/core"
    configuracion_sii.guardar_gdexpress(
        "perfil", "22222222-2", True, "clave-segunda", url=url_nueva, permitir_http=False,
    )
    configuracion_sii.guardar_gdexpress("perfil", "11111111-1", True)
    anterior.unlink()

    for rut, url, clave in (("11111111-1", url_heredada, "clave-primera"),
                            ("22222222-2", url_nueva, "clave-segunda")):
        cliente = documents._cliente_gdexpress("perfil", rut)
        try:
            assert cliente.base_url == url
            assert cliente._sesion.headers["AuthKey"] == clave
        finally:
            cliente.close()
    assert configuracion_sii.conexion_gdexpress_para_empresa("otro", "11111111-1") is None

    configuracion_sii.guardar_gdexpress("perfil", "22222222-2", False)
    assert configuracion_sii.conexion_gdexpress_para_empresa("perfil", "22222222-2") is None
    configuracion_sii.guardar_gdexpress("perfil", "22222222-2", True)
    assert configuracion_sii.conexion_gdexpress_para_empresa("perfil", "22222222-2")["url"] == url_nueva
