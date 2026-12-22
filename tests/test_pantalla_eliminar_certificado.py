"""La pantalla informa el alcance y exige confirmar la limpieza."""
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


def test_eliminar_certificado_muestra_facturas_y_permuta_la_lista():
    perfiles = [
        {"id": "perfil-a", "nombre": "Perfil A", "rut": "11111111-1"},
        {"id": "perfil-b", "nombre": "Perfil B", "rut": "22222222-2"},
    ]
    eliminaciones = []

    def responder(ruta):
        path = urlparse(ruta.request.url).path
        metodo = ruta.request.method
        if path == "/api/configuracion/sii" and metodo == "GET":
            datos = {"activo": perfiles[0]["id"] if perfiles else None, "perfiles": perfiles}
        elif path == "/api/configuracion/sii/perfil-a/limpieza":
            datos = {"nombre": "Perfil A", "empresas_exclusivas": 2,
                     "empresas_compartidas": 1, "facturas_a_eliminar": 14,
                     "facturas_compartidas_conservadas": 3}
        elif path == "/api/configuracion/sii/perfil-a" and metodo == "DELETE":
            eliminaciones.append(ruta.request.post_data_json)
            perfiles.pop(0)
            datos = {"facturas_a_eliminar": 14, "archivos_pendientes": []}
        elif path == "/api/configuracion/sii/perfil-a":
            datos = {"nombre": "Perfil A", "rut": "11111111-1",
                     "certificado_configurado": True}
        else:
            datos = {}
        ruta.fulfill(status=200, content_type="application/json", body=json.dumps(datos))

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        estaticos = Path(__file__).parents[1] / "app" / "static"
        pagina.route("http://test.local/configuracion", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            path=estaticos / "configuracion.html",
        ))
        pagina.route("**/dialogos.js", lambda ruta: ruta.fulfill(path=estaticos / "dialogos.js"))
        pagina.route("**/dialogos.css", lambda ruta: ruta.fulfill(path=estaticos / "dialogos.css"))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/configuracion")
        pagina.get_by_role("searchbox", name="Buscar certificados").fill("Perfil B")
        assert pagina.locator('.perfil[data-id="perfil-a"]').is_hidden()
        assert pagina.locator('.perfil[data-id="perfil-b"]').is_visible()
        pagina.get_by_role("searchbox", name="Buscar certificados").fill("")
        pagina.get_by_role("button", name="Perfil A").click()
        boton = pagina.get_by_role("button", name="Eliminar certificado y facturas")
        boton.wait_for(state="visible")

        boton.click()
        dialogo = pagina.get_by_role("dialog", name="Eliminar el certificado «Perfil A»")
        expect(dialogo).to_contain_text("14 facturas")
        expect(dialogo).to_contain_text("3 facturas de empresas compartidas")
        dialogo.get_by_role("button", name="Cancelar").click()
        expect(dialogo).to_be_hidden()
        assert eliminaciones == []

        boton.click()
        dialogo.get_by_role("button", name="Eliminar certificado").click()
        pagina.get_by_text("Certificado eliminado. Se quitaron 14 facturas.").wait_for()
        assert eliminaciones == [{"confirmar": True, "facturas_esperadas": 14,
                                 "empresas_esperadas": 2}]
        assert pagina.locator('.perfil[data-id="perfil-a"]').count() == 0
        assert pagina.locator('.perfil[data-id="perfil-b"]').count() == 1
        assert pagina.locator("#form").is_hidden()
        navegador.close()
