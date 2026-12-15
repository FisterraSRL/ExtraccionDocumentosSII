"""Consulta documentos recibidos de GDExpress sin exponer la AuthKey al navegador."""
from __future__ import annotations

import base64
import binascii
import math
import re
from datetime import date
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import requests


class GDExpressError(RuntimeError):
    """Error apto para mostrar sin incluir URLs privadas ni credenciales."""


_RUT = re.compile(r"^\d{1,8}-[0-9K]$")
_TIPO = re.compile(r"^\d{1,3}$")
_FOLIO = re.compile(r"^\d{1,12}$")
_NUMERO = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_LIMITE_RESPUESTA = 25 * 1024 * 1024


def _nombre(nodo: ET.Element) -> str:
    return nodo.tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def _hijo(nodo: ET.Element | None, nombre: str) -> ET.Element | None:
    return next((h for h in nodo if _nombre(h) == nombre), None) if nodo is not None else None


def _hijos(nodo: ET.Element | None, nombre: str) -> list[ET.Element]:
    return [h for h in nodo if _nombre(h) == nombre] if nodo is not None else []


def _campo(nodo: ET.Element | None, nombre: str) -> str:
    hijo = _hijo(nodo, nombre)
    return (hijo.text or "").strip() if hijo is not None else ""


def _importe(nodo: ET.Element | None, nombre: str, alternativo: str = "") -> float | None:
    texto = _campo(nodo, nombre) or (_campo(nodo, alternativo) if alternativo else "")
    if not texto:
        return None
    if not _NUMERO.fullmatch(texto):
        raise GDExpressError("GDExpress devolvió un importe inválido en el XML.")
    valor = float(texto)
    if not math.isfinite(valor):
        raise GDExpressError("GDExpress devolvió un importe fuera de rango.")
    return valor


def _xml(datos: bytes) -> ET.Element:
    if len(datos) > _LIMITE_RESPUESTA or b"<!DOCTYPE" in datos.upper() or b"<!ENTITY" in datos.upper():
        raise GDExpressError("GDExpress devolvió un XML no admitido.")
    try:
        return ET.fromstring(datos)
    except (ET.ParseError, ValueError, LookupError) as exc:
        raise GDExpressError("GDExpress devolvió un XML que no se pudo leer.") from exc


def _archivo(nodo: ET.Element) -> bytes:
    texto = "".join(_campo(nodo, "Data").split())
    if not texto or len(texto) > 4 * _LIMITE_RESPUESTA:
        raise GDExpressError("GDExpress no devolvió el archivo solicitado.")
    try:
        datos = base64.b64decode(texto, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise GDExpressError("GDExpress devolvió un archivo inválido.") from exc
    if len(datos) > _LIMITE_RESPUESTA:
        raise GDExpressError("El archivo devuelto por GDExpress supera el tamaño admitido.")
    return datos


def _fecha(texto: str) -> date:
    try:
        return date.fromisoformat(texto)
    except ValueError as exc:
        raise GDExpressError("GDExpress devolvió una fecha inválida.") from exc


def validar_url(base_url: str | None, *, permitir_http: bool = False) -> str:
    """Valida el destino sin consultar la red ni exponerlo en errores."""
    limpia = (base_url or "").strip()
    if not limpia:
        raise GDExpressError("Configurá la URL base de GDExpress en la ficha de esta empresa.")
    if any(caracter.isspace() for caracter in limpia) or "?" in limpia or "#" in limpia:
        raise GDExpressError("Configurá una URL base válida de GDExpress.")
    try:
        url = urlsplit(limpia)
        _ = url.port
    except ValueError as exc:
        raise GDExpressError("Configurá una URL base válida de GDExpress.") from exc
    if (url.scheme not in {"https", "http"} or not url.netloc or not url.hostname
            or url.username or url.password or url.query or url.fragment):
        raise GDExpressError("Configurá una URL base válida de GDExpress.")
    if url.scheme == "http" and not permitir_http:
        raise GDExpressError("La URL de GDExpress usa HTTP. Autorizá su uso explícitamente en Configuración.")
    return limpia.rstrip("/")


class GDExpressClient:
    def __init__(self, base_url: str | None, auth_key: str, *, permitir_http: bool = False):
        limpia = validar_url(base_url, permitir_http=permitir_http)
        if not auth_key or "\n" in auth_key or "\r" in auth_key:
            raise GDExpressError("Configurá la AuthKey de GDExpress para esta empresa.")
        self.base_url = limpia
        self._sesion = requests.Session()
        self._sesion.trust_env = False
        self._sesion.headers.update({"AuthKey": auth_key, "Accept": "application/xml"})

    def close(self) -> None:
        self._sesion.close()

    def _llamar(self, ruta: str, cuerpo: dict | None = None) -> ET.Element:
        try:
            respuesta = self._sesion.request(
                "POST" if cuerpo is not None else "GET", f"{self.base_url}/{ruta}",
                json=cuerpo, timeout=(6, 35), allow_redirects=False, stream=True,
            )
            with respuesta:
                if respuesta.status_code in {401, 403}:
                    raise GDExpressError("GDExpress rechazó la AuthKey o sus permisos.")
                if respuesta.status_code != 200:
                    raise GDExpressError(f"GDExpress respondió HTTP {respuesta.status_code}.")
                contenido = bytearray()
                for bloque in respuesta.iter_content(65536):
                    contenido.extend(bloque)
                    if len(contenido) > _LIMITE_RESPUESTA:
                        raise GDExpressError("La respuesta de GDExpress supera el tamaño admitido.")
        except requests.RequestException as exc:
            raise GDExpressError("No se pudo conectar con GDExpress dentro del tiempo disponible.") from exc
        xml = _xml(bytes(contenido))
        if _campo(xml, "Result") != "0":
            raise GDExpressError("GDExpress no pudo completar la operación solicitada.")
        return xml

    def buscar_recibidos(self, receptor: str, desde: date, hasta: date) -> list[dict]:
        if not _RUT.fullmatch(receptor) or desde > hasta:
            raise GDExpressError("La empresa o el período de GDExpress no son válidos.")
        filtro = f"(RUTRecep:{receptor} AND TimeStamp:[{desde.isoformat()} TO {hasta.isoformat()}])"
        consulta = base64.b64encode(filtro.encode("utf-8")).decode("ascii")
        documentos: list[dict] = []
        vistos: set[tuple[str, str, str]] = set()
        total: int | None = None
        pagina = 1
        while total is None or len(documentos) < total:
            respuesta = self._llamar("PaginatedSearch", {
                "environment": "P", "group": "R", "query": consulta,
                "page": pagina, "pageSize": 50,
            })
            texto_total = _campo(respuesta, "TotalDocuments")
            if not texto_total.isdigit():
                raise GDExpressError("GDExpress devolvió un total de documentos inválido.")
            cantidad = int(texto_total)
            if total is not None and total != cantidad:
                raise GDExpressError("La lista de GDExpress cambió durante la consulta. Volvé a sincronizar.")
            total = cantidad
            if not total:
                break
            xml = _xml(_archivo(respuesta))
            lote = _hijos(xml, "document")
            if _nombre(xml) != "documents" or not lote or len(documentos) + len(lote) > total:
                raise GDExpressError("GDExpress devolvió una página de documentos incompleta.")
            for nodo in lote:
                emisor = _campo(nodo, "RUTEmisor").upper()
                tipo = _campo(nodo, "TipoDTE")
                folio = _campo(nodo, "Folio")
                fecha_recepcion = _fecha(_campo(nodo, "TimeStamp")[:10])
                identidad = (emisor, tipo, folio)
                if (_campo(nodo, "RUTRecep").upper() != receptor or not _RUT.fullmatch(emisor)
                        or not _TIPO.fullmatch(tipo) or not _FOLIO.fullmatch(folio)
                        or not desde <= fecha_recepcion <= hasta or identidad in vistos):
                    raise GDExpressError("GDExpress devolvió un documento repetido o ajeno a la empresa.")
                vistos.add(identidad)
                documentos.append({"proveedor_rut": emisor, "tipo": tipo, "folio": folio,
                                   "proveedor_nombre": _campo(nodo, "IssuerName"),
                                   "recepcion": fecha_recepcion,
                                   "total": _importe(nodo, "MntTotal", "TotalAmount")})
            pagina += 1
        return documentos

    def recuperar_detalle(self, receptor: str, resumen: dict) -> dict:
        emisor, tipo, folio = resumen["proveedor_rut"], resumen["tipo"], resumen["folio"]
        if (not _RUT.fullmatch(receptor) or not _RUT.fullmatch(emisor)
                or not _TIPO.fullmatch(tipo) or not _FOLIO.fullmatch(folio)):
            raise GDExpressError("La identidad del documento GDExpress no es válida.")
        respuesta = self._llamar("RecoverXML_V2", {
            "environment": "P", "group": "R", "rut": emisor, "docType": tipo,
            "folio": folio, "isForDistribution": "false",
        })
        crudo = _archivo(respuesta)
        xml = _xml(crudo)
        documento = None
        for candidato in xml.iter():
            cabecera = _hijo(candidato, "Encabezado")
            identificacion = _hijo(cabecera, "IdDoc")
            if (_campo(identificacion, "TipoDTE") == tipo
                    and _campo(identificacion, "Folio") == folio
                    and _campo(_hijo(cabecera, "Emisor"), "RUTEmisor").upper() == emisor
                    and _campo(_hijo(cabecera, "Receptor"), "RUTRecep").upper() == receptor):
                documento = candidato
                break
        if documento is None:
            raise GDExpressError("El XML de GDExpress no corresponde al documento seleccionado.")
        cabecera = _hijo(documento, "Encabezado")
        totales = _hijo(cabecera, "Totales")
        if totales is None:
            raise GDExpressError("El XML de GDExpress no trae totales.")
        total = _importe(totales, "MntTotal")
        if total is None or (resumen.get("total") is not None and abs(total - resumen["total"]) > 1):
            raise GDExpressError("El total del XML no coincide con el listado de GDExpress.")
        items = []
        for item in _hijos(documento, "Detalle"):
            nombre, descripcion = _campo(item, "NmbItem"), _campo(item, "DscItem")
            texto = nombre + (" — " + descripcion if descripcion and descripcion != nombre else "") if nombre else descripcion
            cantidad, precio = _importe(item, "QtyItem"), _importe(item, "PrcItem")
            subtotal = _importe(item, "MontoItem")
            descuento, recargo = _importe(item, "DescuentoMonto"), _importe(item, "RecargoMonto")
            derivado = None
            if precio is None and cantidad not in (None, 0) and subtotal is not None:
                precio = subtotal / cantidad
                derivado = "precio"
            elif cantidad is None and precio not in (None, 0) and subtotal is not None:
                cantidad = subtotal / precio
                derivado = "cantidad"
            cuadra = (cantidad is None or precio is None or subtotal is None or
                      abs(cantidad * precio - (descuento or 0) + (recargo or 0) - subtotal)
                      <= max(1, abs(subtotal) * .01))
            items.append({"desc": texto or "Ítem sin descripción", "cant": cantidad,
                          "precio": precio, "subtotal": subtotal,
                          "codigo": _campo(_hijo(item, "CdgItem"), "VlrCodigo") or None,
                          "descuento_pct": _importe(item, "DescuentoPct"),
                          "descuento_monto": descuento, "derivado": derivado,
                          "cuadra": cuadra})
        descuentos = []
        ajuste_no_interpretado = False
        for ajuste in _hijos(documento, "DscRcgGlobal"):
            if _campo(ajuste, "TpoMov") != "D":
                continue
            importe = _importe(ajuste, "MontoDR")
            if importe is None and _campo(ajuste, "TpoValor") == "$":
                importe = _importe(ajuste, "ValorDR")
            if importe is not None and importe > 0:
                descuentos.append({"importe": importe})
            else:
                ajuste_no_interpretado = True
        try:
            original = crudo.decode("utf-8-sig")
        except UnicodeDecodeError:
            original = crudo.decode("latin-1")
        ref = _hijo(documento, "Referencia")
        folio_ref = _campo(ref, "FolioRef")
        return {
            "fila": {"tipo": tipo, "folio": int(folio), "proveedor_rut": emisor,
                     "proveedor_nombre": _campo(_hijo(cabecera, "Emisor"), "RznSoc")
                     or resumen["proveedor_nombre"] or emisor,
                     "fecha": _fecha(_campo(_hijo(cabecera, "IdDoc"), "FchEmis")),
                     "neto": _importe(totales, "MntNeto"), "exento": _importe(totales, "MntExe"),
                     "iva": _importe(totales, "IVA"), "total": total,
                     "tipo_doc_ref": _campo(ref, "TpoDocRef") or None,
                     "folio_doc_ref": int(folio_ref) if folio_ref.isdigit() else None},
            "items": items, "descuentos_globales": descuentos,
            "observacion": ("El XML contiene un descuento global cuyo importe no se pudo determinar."
                            if ajuste_no_interpretado else None),
            "xml_original": original,
        }

    def recuperar_pdf(self, emisor: str, tipo: str, folio: int | str) -> bytes:
        folio = str(folio)
        if not _RUT.fullmatch(emisor) or not _TIPO.fullmatch(tipo) or not _FOLIO.fullmatch(folio):
            raise GDExpressError("La identidad del PDF GDExpress no es válida.")
        archivo = _archivo(self._llamar(f"RecoverPDF_V2/P/R/{emisor}/{tipo}/{folio}"))
        if not archivo.startswith(b"%PDF-"):
            raise GDExpressError("GDExpress no devolvió un PDF válido.")
        return archivo
