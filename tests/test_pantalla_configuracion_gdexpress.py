"""La configuración de GDExpress se edita sin revelar la clave al listar empresas."""
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


def test_empresa_gdexpress_se_guarda_y_la_authkey_se_muestra_solo_al_pedirla():
    guardados = []
    guardados_perfil = []
    consultas_revelado = []
    conexiones_guardadas = []
    conexion = {"url": "", "permitir_http": False, "origen": "servidor"}
    estado = {"usa_gdexpress": False, "auth_key_configurada": False}
    perfil_detalle = {"nombre": "Certificado de prueba", "rut": "00000000-0",
                      "certificado_configurado": True, "subtipo_codigo": "FC",
                      "workflow_codigo": "FLUJO_INICIAL"}

    def responder(ruta):
        path = urlparse(ruta.request.url).path
        if path == "/api/configuracion/sii":
            datos = {"activo": "perfil-a", "perfiles": [
                {"id": "perfil-a", "nombre": "Certificado de prueba", "rut": "00000000-0"},
            ]}
        elif path == "/api/configuracion/sii/perfil-a":
            if ruta.request.method == "PATCH":
                guardados_perfil.append(ruta.request.post_data_json)
                perfil_detalle.update({
                    "subtipo_codigo": guardados_perfil[-1]["subtipo_codigo"],
                    "workflow_codigo": guardados_perfil[-1]["workflow_codigo"],
                })
            datos = perfil_detalle
        elif path == "/api/configuracion/gdexpress":
            if ruta.request.method == "PUT":
                conexiones_guardadas.append(ruta.request.post_data_json)
                conexion.update(conexiones_guardadas[-1])
            datos = conexion
        elif path == "/api/configuracion/sii/perfil-a/empresas-gdexpress":
            datos = {"consultado": True, "gdexpress_url_configurada": False,
                     "gdexpress_transporte_seguro": None, "empresas": [
                {"rut": "11111111-1", "nombre": "Empresa de prueba",
                 "en_portal_fe": False, **estado},
                *[{"rut": f"{indice:08d}-1", "nombre": f"Empresa ficticia {indice}",
                   "en_portal_fe": False, "usa_gdexpress": False,
                   "auth_key_configurada": False} for indice in range(20)],
            ]}
        elif path.endswith("/revelar"):
            consultas_revelado.append(path)
            datos = {"valor": "CLAVE_FICTICIA"}
        elif ruta.request.method == "PUT":
            recibido = ruta.request.post_data_json
            guardados.append(recibido)
            estado.update({"usa_gdexpress": recibido["usa_gdexpress"],
                           "auth_key_configurada": bool(recibido["auth_key"]) or estado["auth_key_configurada"]})
            datos = estado.copy()
        else:
            datos = {}
        ruta.fulfill(status=200, content_type="application/json", body=json.dumps(datos))

    with sync_playwright() as playwright:
        navegador = playwright.chromium.launch(headless=True)
        pagina = navegador.new_page()
        html = (Path(__file__).parents[1] / "app/static/configuracion.html").read_text(encoding="utf-8")
        pagina.route("http://test.local/configuracion", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html", body=html,
        ))
        pagina.route("http://test.local/configuracion/empresas", lambda ruta: ruta.fulfill(
            status=200, content_type="text/html",
            body=(Path(__file__).parents[1] / "app/static/empresas-certificado.html").read_text(encoding="utf-8"),
        ))
        pagina.route("**/api/**", responder)
        pagina.goto("http://test.local/configuracion")
        expect(pagina.locator("#gdUrl")).to_have_value("")
        pagina.locator("#gdUrl").fill("http://gdexpress.example.test/api/Core.svc/core")
        pagina.locator("#gdHttp").check()
        pagina.get_by_role("button", name="Guardar conexión GDExpress").click()
        expect(pagina.locator("#mensajeConexionGD")).to_contain_text("guardada")
        assert conexiones_guardadas == [{
            "url": "http://gdexpress.example.test/api/Core.svc/core", "permitir_http": True,
        }]
        assert pagina.locator("header.cabecera-pagina a.volver").get_attribute("href") == "/"
        pagina.get_by_role("button", name="Certificado de prueba").click()
        expect(pagina.locator("#gdTransporte")).to_contain_text("URL base de GDExpress")
        expect(pagina.locator("#subtipoDefecto")).to_have_value("FC")
        expect(pagina.locator("#workflowDefecto")).to_have_value("FLUJO_INICIAL")
        marco = pagina.frame_locator("#gdFrame")
        fila = marco.locator(".gd-fila").first
        fila.wait_for()
        assert marco.locator("html").evaluate(
            "e => e.ownerDocument.scrollingElement.scrollHeight > e.ownerDocument.scrollingElement.clientHeight"
        )
        pagina_arriba = pagina.evaluate("scrollY")
        assert marco.locator("html").evaluate(
            "e => {const s=e.ownerDocument.scrollingElement; s.scrollTop=s.scrollHeight; return s.scrollTop}"
        ) > 0
        assert pagina.evaluate("scrollY") == pagina_arriba
        marco.locator("html").evaluate("e => e.ownerDocument.scrollingElement.scrollTop=0")
        assert "CLAVE_FICTICIA" not in marco.locator("#gdLista").inner_text()
        assert consultas_revelado == []

        fila.locator(".gd-check").check()
        fila.locator(".gd-clave").fill("CLAVE_FICTICIA")
        fila.locator(".gd-auth .gd-guardar").click()
        assert guardados == [{"usa_gdexpress": True, "auth_key": "CLAVE_FICTICIA"}]
        expect(fila.locator(".gd-clave")).to_have_value("")
        assert fila.locator(".gd-clave").get_attribute("type") == "password"

        fila.locator(".gd-mostrar").click()
        assert len(consultas_revelado) == 1
        expect(fila.locator(".gd-clave")).to_have_value("CLAVE_FICTICIA")
        fila.locator(".gd-mostrar").click()
        assert fila.locator(".gd-clave").input_value() == ""
        fila.locator(".gd-check").uncheck()
        fila.locator(".gd-guardar-apagado").click()
        expect(fila.locator(".gd-mensaje")).to_have_text("Configuración guardada.")
        assert guardados[-1] == {"usa_gdexpress": False, "auth_key": None}
        pagina.locator("#subtipoDefecto").fill("FC_ESPECIAL")
        pagina.locator("#workflowDefecto").fill("FLUJO_NUEVO")
        pagina.locator("#guardar").click()
        expect(pagina.locator("#subtipoDefecto")).to_have_value("FC_ESPECIAL")
        expect(pagina.locator("#workflowDefecto")).to_have_value("FLUJO_NUEVO")
        assert guardados_perfil[-1]["subtipo_codigo"] == "FC_ESPECIAL"
        assert guardados_perfil[-1]["workflow_codigo"] == "FLUJO_NUEVO"
        navegador.close()
