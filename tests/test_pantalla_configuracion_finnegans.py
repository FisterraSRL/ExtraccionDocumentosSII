"""Las credenciales particulares se guardan por empresa sin mostrarse al listar."""
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


def test_configurar_base_finnegans_de_empresa_y_revelar_solo_a_pedido():
    guardados = []
    revelados = []
    estado = {"usa_otra_base_finnegans": False, "client_id_configurado": False,
              "client_secret_configurado": False, "subtipo_codigo": "", "workflow_codigo": "",
              "condicion_pago_codigo": ""}

    def responder(ruta):
        path = urlparse(ruta.request.url).path
        if path == "/api/configuracion/sii":
            datos = {"activo": "perfil-test", "perfiles": [
                {"id": "perfil-test", "nombre": "Certificado de prueba", "rut": "00000000-0"},
            ]}
        elif path == "/api/configuracion/sii/perfil-test":
            datos = {"nombre": "Certificado de prueba", "rut": "00000000-0",
                     "certificado_configurado": True, "subtipo_codigo": "FC",
                     "workflow_codigo": "FLUJO", "condicion_pago_codigo": "30D"}
        elif path == "/api/configuracion/sii/perfil-test/empresas-gdexpress":
            datos = {"consultado": True, "empresas": [
                {"rut": "11111111-1", "nombre": "Empresa ficticia", "en_portal_fe": True,
                 "usa_gdexpress": False, "auth_key_configurada": False, **estado},
            ]}
        elif path.endswith("/revelar"):
            revelados.append(ruta.request.post_data_json["campo"])
            datos = {"valor": "secreto-ficticio"}
        elif ruta.request.method == "PUT" and "/empresas-finnegans/" in path:
            guardados.append(ruta.request.post_data_json)
            estado.update({"usa_otra_base_finnegans": True,
                           "client_id_configurado": True, "client_secret_configurado": True,
                           "subtipo_codigo": guardados[-1]["subtipo_codigo"],
                           "workflow_codigo": guardados[-1]["workflow_codigo"],
                           "condicion_pago_codigo": guardados[-1]["condicion_pago_codigo"]})
            datos = estado.copy()
        else:
            datos = {}
        ruta.fulfill(status=200, content_type="application/json", body=json.dumps(datos))

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        raiz = Path(__file__).parents[1] / "app" / "static"
        pagina.route("http://test.local/configuracion", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            body=(raiz / "configuracion.html").read_text(encoding="utf-8"),
        ))
        pagina.route("http://test.local/configuracion/empresas", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            body=(raiz / "empresas-certificado.html").read_text(encoding="utf-8"),
        ))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/configuracion")
        pagina.get_by_role("button", name="Certificado de prueba").click()
        fila = pagina.frame_locator("#gdFrame").locator(".gd-fila").first
        fila.wait_for()
        assert "secreto-ficticio" not in fila.inner_text()
        assert revelados == []
        condicion = fila.get_by_label("Código de condición de pago")
        expect(pagina.get_by_label("Código de condición de pago predeterminado")).to_have_value("30D")
        expect(condicion).to_be_hidden()
        expect(fila.locator(".fin-workflow")).to_be_hidden()

        fila.locator(".fin-check").check()
        expect(condicion).to_be_visible()
        fila.locator(".fin-client-id").fill("id-ficticio")
        fila.locator(".fin-client-secret").fill("secreto-ficticio")
        fila.locator(".fin-subtipo").fill("FCALT")
        fila.locator(".fin-workflow").fill("FLUJO_ALT")
        condicion.fill("CONTADO")
        fila.locator(".fin-guardar").click()
        expect(fila.locator(".fin-mensaje")).to_have_text("Configuración Finnegans guardada.")
        assert guardados == [{"usa_otra_base_finnegans": True,
                             "client_id": "id-ficticio", "client_secret": "secreto-ficticio",
                             "subtipo_codigo": "FCALT", "workflow_codigo": "FLUJO_ALT",
                             "condicion_pago_codigo": "CONTADO"}]
        expect(condicion).to_have_value("CONTADO")
        expect(fila.locator(".fin-client-secret")).to_have_value("")
        assert fila.locator(".fin-client-secret").get_attribute("type") == "password"
        assert "secreto-ficticio" not in fila.inner_text()
        fila.locator(".fin-mostrar-secret").click()
        expect(fila.locator(".fin-client-secret")).to_have_value("secreto-ficticio")
        assert revelados == ["client_secret"]
        fila.locator(".fin-mostrar-secret").click()
        expect(fila.locator(".fin-client-secret")).to_have_value("")
        fila.locator(".fin-check").uncheck()
        expect(condicion).to_be_hidden()
        navegador.close()
