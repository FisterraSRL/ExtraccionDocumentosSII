"""La bandeja y Equivalencias usan el catálogo de la empresa SII elegida."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


EMPRESAS = [
    {"rut": "11111111-1", "nombre_mostrado": "Base particular",
     "usa_otra_base_finnegans": True},
    {"rut": "22222222-2", "nombre_mostrado": "Base del certificado",
     "usa_otra_base_finnegans": False},
]


def test_bandeja_asegura_catalogo_particular_al_seleccionar_empresa():
    consultas = []

    def responder(ruta):
        url = urlparse(ruta.request.url)
        consultas.append((url.path, parse_qs(url.query).get("empresa_rut", [""])[0]))
        if url.path == "/api/sesion":
            datos = {"autenticado": True, "configurada": True, "sin_login": True}
        elif url.path == "/api/empresas":
            datos = EMPRESAS
        elif url.path == "/api/certificados-disponibles":
            datos = {"activo": "perfil-prueba", "perfiles": [{"id": "perfil-prueba", "nombre": "Prueba"}]}
        elif url.path == "/api/productos/asegurar":
            datos = {"cantidad": 3, "ultima_sincronizacion": "2026-10-01", "sincronizado": True}
        elif url.path == "/api/productos/estado":
            datos = {"cantidad": 7, "ultima_sincronizacion": "2026-10-01"}
        elif url.path == "/api/finnegans/parametros-envio":
            rut = parse_qs(url.query).get("empresa_rut", [""])[0]
            datos = {"workflow_codigo": "PRUEBA", "subtipo_codigo": "FC",
                     "condicion_pago_codigo": "CONTADO" if rut == "11111111-1" else "30D"}
        elif url.path == "/api/finnegans/empresas-permitidas":
            rut = parse_qs(url.query).get("empresa_rut", [""])[0]
            sucursal = ({"codigo": "ALT", "nombre": "Base particular S.p.A."}
                        if rut == "11111111-1" else
                        {"codigo": "CERT", "nombre": "Base del certificado"})
            datos = {"perfil": "perfil-prueba", "empresas": [sucursal]}
        elif url.path == "/api/documents":
            datos = []
        else:
            datos = {}
        ruta.fulfill(status=200, content_type="application/json", body=json.dumps(datos))

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        pagina.route("http://test.local/", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            body=(Path(__file__).parents[1] / "app/static/index.html").read_text(encoding="utf-8"),
        ))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/")
        origen = pagina.locator("#empresaSelect")
        origen.locator('option[value="11111111-1"]').wait_for(state="attached")
        origen.select_option("11111111-1")
        destino = pagina.locator("#empresaDestino")
        expect(destino).to_have_value("ALT")
        assert destino.locator("option[value=CERT]").count() == 0
        condicion = pagina.get_by_role("textbox", name="Condición de pago")
        expect(condicion).to_have_value("CONTADO")
        expect(condicion).to_be_editable()
        condicion.fill("PAGO_EDITADO")
        pagina.wait_for_function("document.querySelector('#productosEstado').textContent.includes('3 productos')")
        assert ("/api/productos/asegurar", "11111111-1") in consultas
        origen.select_option("22222222-2")
        expect(destino).to_have_value("CERT")
        assert destino.locator("option[value=ALT]").count() == 0
        expect(condicion).to_have_value("30D")
        pagina.wait_for_function("document.querySelector('#productosEstado').textContent.includes('7 productos')")
        assert ("/api/productos/estado", "22222222-2") in consultas
        assert ("/api/productos/asegurar", "22222222-2") not in consultas
        navegador.close()


def test_equivalencias_usa_empresa_y_permite_resincronizar_su_catalogo():
    consultas = []

    def responder(ruta):
        url = urlparse(ruta.request.url)
        rut = parse_qs(url.query).get("empresa_rut", [""])[0]
        consultas.append((url.path, rut, ruta.request.method))
        if url.path == "/api/empresas":
            datos = EMPRESAS
        elif url.path == "/api/productos/asegurar":
            datos = {"cantidad": 3, "sincronizado": True}
        elif url.path == "/api/productos/sincronizar":
            datos = {"cantidad": 4, "ultima_sincronizacion": "2026-10-01"}
        elif url.path == "/api/productos/estado":
            datos = {"cantidad": 7, "ultima_sincronizacion": "2026-10-01"}
        elif url.path == "/api/equivalencias":
            datos = {"total": 0, "pagina": 1, "limite": 50, "filas": [],
                     "perfil_id": "perfil-prueba",
                     "contexto_id": "empresa-prueba" if rut == "11111111-1" else "perfil-prueba"}
        else:
            datos = {}
        ruta.fulfill(status=200, content_type="application/json", body=json.dumps(datos))

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        pagina.route("http://test.local/equivalencias", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            body=(Path(__file__).parents[1] / "app/static/equivalencias.html").read_text(encoding="utf-8"),
        ))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/equivalencias")
        pagina.wait_for_function("document.querySelector('#estadoCatalogo').textContent.includes('3 productos')")
        assert ("/api/productos/asegurar", "11111111-1", "POST") in consultas
        pagina.locator("#sincronizarCatalogo").click()
        pagina.wait_for_function("document.querySelector('#estadoCatalogo').textContent.includes('4 productos')")
        assert ("/api/productos/sincronizar", "11111111-1", "POST") in consultas
        pagina.locator("#empresaSii").select_option("22222222-2")
        pagina.wait_for_function("document.querySelector('#estadoCatalogo').textContent.includes('7 productos')")
        assert ("/api/productos/estado", "22222222-2", "GET") in consultas
        pagina.locator("#sincronizarCatalogo").click()
        pagina.wait_for_function("(document.querySelector('#estadoCatalogo').textContent.includes('4 productos') && !document.querySelector('#sincronizarCatalogo').disabled)")
        assert ("/api/productos/sincronizar", "22222222-2", "POST") in consultas
        navegador.close()
