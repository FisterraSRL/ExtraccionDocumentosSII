"""Configuración de los certificados con los que Playwright se autentica ante el SII."""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import tempfile
import json
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.serialization import pkcs12

from app.config import settings
from app.configuracion_gdexpress import obtener_heredada
from app.gdexpress import GDExpressError, validar_url

RAIZ = Path(__file__).resolve().parent.parent
ARCHIVO_ENV = RAIZ / ".env"
DIRECTORIO_SECRETOS = RAIZ / "secrets"
ARCHIVO_CERTIFICADO = DIRECTORIO_SECRETOS / "certificado.pfx"
ARCHIVO_PERFILES = DIRECTORIO_SECRETOS / "sii_certificados.json"
MAXIMO_CERTIFICADO = 10 * 1024 * 1024
_RUT = re.compile(r"^[0-9.]+-[0-9Kk]$")
_CODIGO_FINNEGANS = re.compile(r"^[A-Za-z0-9._-]{0,80}$")


class ConfiguracionSIIError(RuntimeError):
    """La configuracion local del certificado no es valida."""


class PerfilActivoCambiadoError(ConfiguracionSIIError):
    """Otra pestaña activó otro certificado durante la operación."""


class CertificadoDuplicadoError(ConfiguracionSIIError):
    """El archivo ya fue cargado en otro perfil local."""


def es_entorno_local(request) -> bool:
    cliente = getattr(request, "client", None)
    return (
        not os.getenv("VERCEL")
        and not os.getenv("AWS_LAMBDA_FUNCTION_NAME")
        and cliente is not None
        and cliente.host in {"127.0.0.1", "::1", "localhost"}
    )


def _perfiles_persistentes() -> bool:
    return os.getenv("SII_PERFILES_PERSISTENTES") == "1"


def _leer_perfiles() -> dict:
    try:
        datos = json.loads(ARCHIVO_PERFILES.read_text(encoding="utf-8"))
        if isinstance(datos.get("perfiles"), dict) and isinstance(datos.get("activo"), str):
            return datos
    except Exception:
        pass
    if _perfiles_persistentes():
        return {"activo": None, "perfiles": {}}
    # Migra la configuración existente como primer perfil sin tocar el certificado.
    if settings.sii_rut and settings.sii_cert_path and settings.sii_cert_password:
        ruta = Path(settings.sii_cert_path)
        huella = None
        if ruta.is_file():
            huella = _huella(ruta.read_bytes())
        return {"activo": "actual", "perfiles": {"actual": {
            "nombre": "Certificado actual", "rut": settings.sii_rut,
            "archivo": Path(settings.sii_cert_path).name,
            "password": settings.sii_cert_password,
            "huella": huella,
        }}}
    return {"activo": None, "perfiles": {}}


def _escribir_perfiles(datos: dict) -> None:
    DIRECTORIO_SECRETOS.mkdir(parents=True, exist_ok=True)
    descriptor, temporal = tempfile.mkstemp(prefix="sii-certificados-", suffix=".json", dir=DIRECTORIO_SECRETOS)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as archivo:
            json.dump(datos, archivo, ensure_ascii=False)
        os.replace(temporal, ARCHIVO_PERFILES)
    except Exception:
        Path(temporal).unlink(missing_ok=True)
        raise


def _archivo_perfil(perfil: dict) -> Path:
    nombre = Path(str(perfil["archivo"])).name
    return DIRECTORIO_SECRETOS / nombre


def _huella(contenido: bytes) -> str:
    return hashlib.sha256(contenido).hexdigest()


def _vigencia(perfil: dict) -> dict:
    """Expone solo fechas y estado; nunca devuelve la clave ni datos del certificado."""
    try:
        _, certificado, _ = pkcs12.load_key_and_certificates(
            _archivo_perfil(perfil).read_bytes(), perfil["password"].encode("utf-8")
        )
        if certificado is None:
            return {}
        ahora = datetime.now(timezone.utc)
        return {
            "certificado_vigente_hasta": certificado.not_valid_after_utc.date().isoformat(),
            "certificado_vencido": ahora > certificado.not_valid_after_utc,
            "certificado_aun_no_vigente": ahora < certificado.not_valid_before_utc,
        }
    except Exception:
        # Un perfil dañado no debe impedir consultar y reparar los demás.
        return {}


def _exigir_vigencia(certificado) -> None:
    ahora = datetime.now(timezone.utc)
    if ahora > certificado.not_valid_after_utc:
        fecha = certificado.not_valid_after_utc.date().isoformat()
        raise ConfiguracionSIIError(
            f"El certificado digital venció el {fecha}. Cargá uno renovado para ingresar al SII."
        )
    if ahora < certificado.not_valid_before_utc:
        fecha = certificado.not_valid_before_utc.date().isoformat()
        raise ConfiguracionSIIError(f"El certificado digital todavía no es válido; comienza el {fecha}.")


def estado() -> dict:
    datos = _leer_perfiles()
    activo = datos["activo"]
    from app.contexto_usuario import actual
    principal = actual()
    if principal and principal.id is not None:
        activo = principal.perfil_id
    perfil = datos["perfiles"].get(activo, {}) if activo else {}
    ruta = _archivo_perfil(perfil) if perfil else ARCHIVO_CERTIFICADO
    return {
        "activo": activo,
        "nombre_activo": perfil.get("nombre") if perfil else None,
        "perfiles": [
            {"id": identificador, "nombre": datos_perfil["nombre"], "rut": datos_perfil["rut"],
             "certificado_configurado": _archivo_perfil(datos_perfil).is_file(),
             "client_id_configurado": bool(datos_perfil.get("client_id")),
             "client_secret_configurado": bool(datos_perfil.get("client_secret")),
             **_vigencia(datos_perfil)}
            for identificador, datos_perfil in datos["perfiles"].items()
        ],
        "rut_configurado": bool(perfil),
        "certificado_configurado": ruta.is_file(),
        "password_configurada": bool(settings.sii_cert_password),
        "ruta": str(ruta.name),
    }


def detalle(identificador: str) -> dict:
    """Devuelve los datos editables sin enviar contraseñas al navegador."""
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    ruta = _archivo_perfil(perfil)
    return {
        "id": identificador,
        "nombre": perfil.get("nombre", ""),
        "rut": perfil.get("rut", ""),
        "certificado_configurado": ruta.is_file(),
        "password_configurada": bool(perfil.get("password")),
        "client_id_configurado": bool(perfil.get("client_id")),
        "client_secret_configurado": bool(perfil.get("client_secret")),
        "subtipo_codigo": perfil.get("finnegans_subtipo_codigo", ""),
        "workflow_codigo": perfil.get("finnegans_workflow_codigo", ""),
        "condicion_pago_codigo": perfil.get("finnegans_condicion_pago_codigo", ""),
        "activo": estado()["activo"] == identificador,
        **_vigencia(perfil),
    }


def _codigo_finnegans(valor: str | None, campo: str) -> str | None:
    if valor is None:
        return None
    codigo = valor.strip()
    if not _CODIGO_FINNEGANS.fullmatch(codigo):
        raise ConfiguracionSIIError(
            f"{campo} debe tener hasta 80 caracteres: letras, números, punto, guion o guion bajo."
        )
    return codigo


def parametros_finnegans_para_perfil(identificador: str) -> dict[str, str]:
    """Códigos efectivos del perfil. Vacío en subtipo conserva el mapeo por tipo SII."""
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    return {
        "workflow_codigo": perfil.get("finnegans_workflow_codigo") or settings.finnegans_workflow or "",
        "subtipo_codigo": perfil.get("finnegans_subtipo_codigo") or "",
        "condicion_pago_codigo": (
            perfil.get("finnegans_condicion_pago_codigo") or settings.finnegans_condicion_pago
        ),
    }


def _finnegans_empresa(identificador: str, rut: str) -> dict:
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        return {}
    return perfil.get("finnegans_empresas", {}).get(rut, {})


def estado_finnegans_empresas(identificador: str) -> dict[str, dict]:
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        return {}
    return {
        rut: {
            "usa_otra_base_finnegans": bool(configuracion.get("usa_otra_base")),
            "client_id_configurado": bool(configuracion.get("client_id")),
            "client_secret_configurado": bool(configuracion.get("client_secret")),
            "subtipo_codigo": configuracion.get("subtipo_codigo", ""),
            "workflow_codigo": configuracion.get("workflow_codigo", ""),
            "condicion_pago_codigo": configuracion.get("condicion_pago_codigo", ""),
        }
        for rut, configuracion in perfil.get("finnegans_empresas", {}).items()
        if isinstance(configuracion, dict)
    }


def guardar_finnegans_empresa(identificador: str, rut: str, usar: bool,
                              client_id: str | None = None, client_secret: str | None = None,
                              subtipo_codigo: str | None = None,
                              workflow_codigo: str | None = None,
                              condicion_pago_codigo: str | None = None) -> dict:
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    configuraciones = perfil.setdefault("finnegans_empresas", {})
    anterior = configuraciones.get(rut, {})
    actualizado = dict(anterior) if isinstance(anterior, dict) else {}
    for campo, valor in (("client_id", client_id), ("client_secret", client_secret)):
        if valor is not None and valor != "":
            limpio = valor.strip()
            if not limpio or len(limpio) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in limpio):
                raise ConfiguracionSIIError("Las credenciales de Finnegans no son válidas.")
            actualizado[campo] = limpio
    if subtipo_codigo is not None:
        actualizado["subtipo_codigo"] = _codigo_finnegans(subtipo_codigo, "Código tipo de documento")
    if workflow_codigo is not None:
        actualizado["workflow_codigo"] = _codigo_finnegans(workflow_codigo, "Workflow")
    if usar and condicion_pago_codigo is not None:
        actualizado["condicion_pago_codigo"] = _codigo_finnegans(
            condicion_pago_codigo, "Código de condición de pago",
        )
    if usar and (not actualizado.get("client_id") or not actualizado.get("client_secret")):
        raise ConfiguracionSIIError("Completá Client_ID y Client_Secret antes de activar otra base Finnegans.")
    actualizado["usa_otra_base"] = usar
    configuraciones[rut] = actualizado
    _escribir_perfiles(datos)
    return estado_finnegans_empresas(identificador)[rut]


def revelar_finnegans_empresa(identificador: str, rut: str, campo: str) -> str:
    if campo not in {"client_id", "client_secret"}:
        raise ConfiguracionSIIError("El campo solicitado no se puede mostrar.")
    valor = _finnegans_empresa(identificador, rut).get(campo)
    if not valor:
        raise ConfiguracionSIIError("Este campo aún no tiene un valor guardado.")
    return valor


def contexto_finnegans(identificador: str, rut: str) -> str:
    """Clave local estable: evita mezclar catálogos y asociaciones de bases distintas."""
    if not _finnegans_empresa(identificador, rut).get("usa_otra_base"):
        return identificador
    firma = hashlib.sha256((identificador + "\0" + rut).encode("utf-8")).hexdigest()[:32]
    return "empresa-" + firma


def credenciales_finnegans_para_empresa(identificador: str, rut: str) -> tuple[str, str, str]:
    configuracion = _finnegans_empresa(identificador, rut)
    if not configuracion.get("usa_otra_base"):
        return credenciales_finnegans_para_perfil(identificador)
    if not configuracion.get("client_id") or not configuracion.get("client_secret"):
        raise ConfiguracionSIIError("Completá las credenciales Finnegans de esta empresa en Configuración.")
    return contexto_finnegans(identificador, rut), configuracion["client_id"], configuracion["client_secret"]


def parametros_finnegans_para_empresa(identificador: str, rut: str) -> dict[str, str]:
    parametros = parametros_finnegans_para_perfil(identificador)
    configuracion = _finnegans_empresa(identificador, rut)
    if configuracion.get("usa_otra_base"):
        parametros["workflow_codigo"] = configuracion.get("workflow_codigo") or parametros["workflow_codigo"]
        parametros["subtipo_codigo"] = configuracion.get("subtipo_codigo") or parametros["subtipo_codigo"]
        parametros["condicion_pago_codigo"] = (
            configuracion.get("condicion_pago_codigo") or parametros["condicion_pago_codigo"]
        )
    return parametros


def revelar(identificador: str, campo: str) -> str:
    """Entrega un solo dato sensible tras una solicitud explícita de Configuración."""
    claves = {
        "password": "password",
        "client_id": "client_id",
        "client_secret": "client_secret",
    }
    if campo not in claves:
        raise ConfiguracionSIIError("El campo solicitado no se puede mostrar.")
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    valor = perfil.get(claves[campo])
    if not valor:
        raise ConfiguracionSIIError("Este campo aún no tiene un valor guardado.")
    return valor


def _conexion_gdexpress(configuracion: dict) -> dict:
    if "url" in configuracion:
        return {"url": configuracion["url"], "permitir_http": configuracion.get("permitir_http") is True}
    if configuracion.get("auth_key"):
        return obtener_heredada(DIRECTORIO_SECRETOS)
    return {"url": "", "permitir_http": False}


def estado_gdexpress(identificador: str, *, incluir_conexion: bool = False) -> dict[str, dict]:
    """Configuración pública por empresa, sin entregar ninguna AuthKey."""
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    estado = {}
    for rut, configuracion in perfil.get("gdexpress_empresas", {}).items():
        if not isinstance(configuracion, dict):
            continue
        empresa = {
            "usa_gdexpress": bool(configuracion.get("usa_gdexpress")),
            "auth_key_configurada": bool(configuracion.get("auth_key")),
        }
        if incluir_conexion:
            try:
                empresa.update(_conexion_gdexpress(configuracion))
            except GDExpressError:
                empresa.update(url="", permitir_http=False)
        estado[rut] = empresa
    return estado


def guardar_gdexpress(identificador: str, rut: str, usar: bool,
                      auth_key: str | None = None, *, url: str | None = None,
                      permitir_http: bool | None = None) -> dict:
    """Guarda la elección y el secreto en el mismo archivo privado que el perfil."""
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    configuraciones = perfil.setdefault("gdexpress_empresas", {})
    anterior = configuraciones.get(rut, {})
    if not isinstance(anterior, dict):
        anterior = {}
    clave = anterior.get("auth_key", "")
    if auth_key is not None and auth_key != "":
        if len(auth_key) > 1000 or any(ord(caracter) < 32 or ord(caracter) == 127 for caracter in auth_key):
            raise ConfiguracionSIIError("La AuthKey de GDExpress no es válida.")
        clave = auth_key.strip()
    if usar and not clave:
        raise ConfiguracionSIIError("Ingresá la AuthKey antes de activar GDExpress para esta empresa.")
    if usar:
        heredada = _conexion_gdexpress(anterior) if url is None or permitir_http is None else {}
        autoriza_http = permitir_http if permitir_http is not None else heredada["permitir_http"]
        base = validar_url(url if url is not None else heredada["url"], permitir_http=autoriza_http)
        configuraciones[rut] = {
            "usa_gdexpress": True, "auth_key": clave,
            "url": base, "permitir_http": autoriza_http,
        }
    elif anterior or clave:
        conexion = anterior or {"url": "", "permitir_http": False}
        configuraciones[rut] = {**conexion, "usa_gdexpress": False, "auth_key": clave}
    else:
        configuraciones.pop(rut, None)
    _escribir_perfiles(datos)
    return {"usa_gdexpress": usar, "auth_key_configurada": bool(clave)}


def revelar_gdexpress(identificador: str, rut: str) -> str:
    """Revela una AuthKey solo a la ruta de administración solicitada explícitamente."""
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    clave = perfil.get("gdexpress_empresas", {}).get(rut, {}).get("auth_key")
    if not clave:
        raise ConfiguracionSIIError("Esta empresa aún no tiene una AuthKey guardada.")
    return clave


def authkey_gdexpress_para_empresa(identificador: str, rut: str) -> str | None:
    """Uso interno: None conserva la sincronización del SII para esta empresa."""
    configuracion = _gdexpress_activa(identificador, rut)
    return configuracion["auth_key"] if configuracion else None


def conexion_gdexpress_para_empresa(identificador: str, rut: str) -> dict | None:
    """Lee la URL y su AuthKey juntas, del mismo certificado y empresa."""
    configuracion = _gdexpress_activa(identificador, rut)
    if configuracion is None:
        return None
    return {**_conexion_gdexpress(configuracion), "auth_key": configuracion["auth_key"]}


def _gdexpress_activa(identificador: str, rut: str) -> dict | None:
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    configuracion = perfil.get("gdexpress_empresas", {}).get(rut, {})
    if not configuracion.get("usa_gdexpress"):
        return None
    clave = configuracion.get("auth_key")
    if not clave:
        raise ConfiguracionSIIError("Configurá la AuthKey de GDExpress para esta empresa.")
    return configuracion


def perfil_activo_id() -> str:
    from app.contexto_usuario import actual

    datos = _leer_perfiles()
    principal = actual()
    identificador = principal.perfil_id if principal and principal.id is not None else datos.get("activo")
    if principal and principal.id is not None and not identificador:
        raise ConfiguracionSIIError("Seleccioná un certificado permitido antes de continuar.")
    if not identificador or identificador not in datos["perfiles"]:
        raise ConfiguracionSIIError("Seleccioná un certificado SII en Configuración antes de continuar.")
    return identificador


def credenciales_finnegans_activas(perfil_esperado: str | None = None) -> tuple[str, str, str]:
    """Lee las credenciales del perfil activo solo para uso interno del backend."""
    datos = _leer_perfiles()
    identificador = perfil_activo_id()
    if not identificador or identificador not in datos["perfiles"]:
        raise ConfiguracionSIIError("Seleccioná un certificado SII en Configuración antes de continuar.")
    if perfil_esperado is not None and identificador != perfil_esperado:
        raise PerfilActivoCambiadoError(
            "El certificado activo cambió. Revisá la vista previa antes de enviar a Finnegans."
        )
    perfil = datos["perfiles"][identificador]
    client_id = perfil.get("client_id")
    client_secret = perfil.get("client_secret")
    if not client_id or not client_secret:
        raise ConfiguracionSIIError(
            "Completá Client_ID y Client_Secret del certificado activo en Configuración."
        )
    return identificador, client_id, client_secret


def credenciales_finnegans_para_perfil(identificador: str) -> tuple[str, str, str]:
    """Para el listado de empresas de administración, sin activar el perfil global."""
    perfil = _leer_perfiles()["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    if not perfil.get("client_id") or not perfil.get("client_secret"):
        raise ConfiguracionSIIError("Completá Client_ID y Client_Secret de este certificado.")
    return identificador, perfil["client_id"], perfil["client_secret"]


def credenciales_sii_activas() -> tuple[str, Path, str, str]:
    identificador = perfil_activo_id()
    perfil = _leer_perfiles()["perfiles"][identificador]
    ruta = _archivo_perfil(perfil)
    if not ruta.is_file():
        raise ConfiguracionSIIError("No se encontró el archivo del certificado seleccionado.")
    return perfil["rut"], ruta, perfil["password"], identificador


def _id_perfil(nombre: str, existentes: dict) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", nombre.lower()).strip("-")[:40] or "certificado"
    identificador = base
    numero = 2
    while identificador in existentes:
        identificador = f"{base}-{numero}"
        numero += 1
    return identificador


def _activar(identificador: str, datos: dict) -> dict:
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    ruta = _archivo_perfil(perfil)
    if not ruta.is_file():
        raise ConfiguracionSIIError("No se encontró el archivo del certificado seleccionado.")
    persistentes = _perfiles_persistentes()
    valores = _valores_perfil(identificador, perfil, str(ruta) if persistentes else f"secrets/{ruta.name}")
    if not persistentes:
        _escribir_env(valores)
    datos["activo"] = identificador
    _escribir_perfiles(datos)
    _configurar_proceso(valores)
    return estado()


def _valores_perfil(identificador: str, perfil: dict, ruta: str) -> dict[str, str]:
    return {"SII_RUT": perfil["rut"], "SII_CERT_PATH": ruta,
            "SII_CERT_PASSWORD": perfil["password"], "SII_PERFIL": identificador}


def _configurar_proceso(valores: dict[str, str | None]) -> None:
    for clave, valor in valores.items():
        object.__setattr__(settings, clave.lower(), valor)
        if valor is None:
            os.environ.pop(clave, None)
        else:
            os.environ[clave] = valor


def restaurar_perfil_persistente() -> None:
    """Carga el perfil activo del volumen en un proceso nuevo."""
    if not _perfiles_persistentes():
        return
    datos = _leer_perfiles()
    identificador = datos["activo"]
    perfil = datos["perfiles"].get(identificador)
    if identificador and perfil:
        _configurar_proceso(_valores_perfil(identificador, perfil, str(_archivo_perfil(perfil))))
    else:
        _configurar_proceso(dict.fromkeys(("SII_RUT", "SII_CERT_PATH", "SII_CERT_PASSWORD", "SII_PERFIL")))


def _validar(rut: str, password: str, contenido: bytes) -> str:
    rut_limpio = rut.strip().upper()
    if not _RUT.fullmatch(rut_limpio):
        raise ConfiguracionSIIError("Ingresá un RUT válido, por ejemplo 12345678-9.")
    if not password:
        raise ConfiguracionSIIError("Ingresá la contraseña del certificado.")
    if not contenido or len(contenido) > MAXIMO_CERTIFICADO:
        raise ConfiguracionSIIError("El certificado debe ser un archivo .pfx/.p12 de hasta 10 MB.")
    try:
        clave, certificado, _ = pkcs12.load_key_and_certificates(contenido, password.encode("utf-8"))
    except Exception as exc:
        raise ConfiguracionSIIError("No se pudo abrir el certificado. Revisá el archivo y la contraseña.") from exc
    if clave is None or certificado is None:
        raise ConfiguracionSIIError("El archivo no contiene una clave privada y certificado juntos.")
    _exigir_vigencia(certificado)
    return rut_limpio


def _escribir_env(valores: dict[str, str]) -> None:
    lineas = ARCHIVO_ENV.read_text(encoding="utf-8") if ARCHIVO_ENV.exists() else ""
    for clave, valor in valores.items():
        patron = re.compile(rf"(?m)^{re.escape(clave)}=.*$")
        nueva = f"{clave}={valor}"
        lineas, cambios = patron.subn(nueva, lineas, count=1)
        if not cambios:
            lineas += ("" if not lineas or lineas.endswith("\n") else "\n") + nueva + "\n"
    descriptor, temporal = tempfile.mkstemp(prefix=".env-", dir=RAIZ)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as archivo:
            archivo.write(lineas)
        os.replace(temporal, ARCHIVO_ENV)
    except Exception:
        Path(temporal).unlink(missing_ok=True)
        raise


def guardar(nombre: str, rut: str, password: str, certificado_b64: str,
            client_id: str = "", client_secret: str | None = "",
            subtipo_codigo: str = "", workflow_codigo: str = "",
            condicion_pago_codigo: str = "") -> dict:
    try:
        contenido = base64.b64decode(certificado_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConfiguracionSIIError("El archivo del certificado llegó incompleto. Elegilo otra vez.") from exc
    rut_limpio = _validar(rut, password, contenido)
    nombre_limpio = nombre.strip()[:80]
    if not nombre_limpio:
        raise ConfiguracionSIIError("Dale un nombre para distinguir este certificado.")
    subtipo = _codigo_finnegans(subtipo_codigo, "Código tipo de documento")
    workflow = _codigo_finnegans(workflow_codigo, "Workflow")
    condicion_pago = _codigo_finnegans(condicion_pago_codigo, "Código de condición de pago")
    datos = _leer_perfiles()
    huella = _huella(contenido)
    for perfil in datos["perfiles"].values():
        huella_existente = perfil.get("huella")
        if not huella_existente:
            archivo_existente = _archivo_perfil(perfil)
            if archivo_existente.is_file():
                huella_existente = _huella(archivo_existente.read_bytes())
        if huella_existente == huella:
            raise CertificadoDuplicadoError(
                f"Este certificado ya está subido en el perfil «{perfil['nombre']}»."
            )
    identificador = _id_perfil(nombre_limpio, datos["perfiles"])
    DIRECTORIO_SECRETOS.mkdir(parents=True, exist_ok=True)
    archivo_final = DIRECTORIO_SECRETOS / f"certificado-{identificador}.pfx"
    descriptor, temporal = tempfile.mkstemp(prefix="certificado-", suffix=".pfx", dir=DIRECTORIO_SECRETOS)
    try:
        with os.fdopen(descriptor, "wb") as archivo:
            archivo.write(contenido)
        os.replace(temporal, archivo_final)
        datos["perfiles"][identificador] = {"nombre": nombre_limpio, "rut": rut_limpio,
                                              "archivo": archivo_final.name, "password": password,
                                              "huella": huella, "client_id": client_id.strip(),
                                              "client_secret": client_secret,
                                              "finnegans_subtipo_codigo": subtipo,
                                              "finnegans_workflow_codigo": workflow,
                                              "finnegans_condicion_pago_codigo": condicion_pago}
        _activar(identificador, datos)
    except Exception as exc:
        Path(temporal).unlink(missing_ok=True)
        raise ConfiguracionSIIError("No se pudo guardar la configuración local.") from exc

    resultado = estado()
    resultado["activo"] = identificador
    resultado["nombre_activo"] = nombre_limpio
    return resultado


def editar(identificador: str, nombre: str, rut: str, password: str | None,
           certificado_b64: str | None, client_id: str | None,
           client_secret: str | None, subtipo_codigo: str | None = None,
           workflow_codigo: str | None = None, condicion_pago_codigo: str | None = None) -> dict:
    """Actualiza un perfil; los secretos omitidos se conservan sin devolverlos."""
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    nombre_limpio = nombre.strip()[:80]
    if not nombre_limpio:
        raise ConfiguracionSIIError("Dale un nombre para distinguir este certificado.")
    rut_limpio = rut.strip().upper()
    if not _RUT.fullmatch(rut_limpio):
        raise ConfiguracionSIIError("Ingresá un RUT válido, por ejemplo 12345678-9.")
    subtipo_nuevo = _codigo_finnegans(subtipo_codigo, "Código tipo de documento")
    workflow_nuevo = _codigo_finnegans(workflow_codigo, "Workflow")
    condicion_pago_nueva = _codigo_finnegans(condicion_pago_codigo, "Código de condición de pago")

    contenido = None
    if certificado_b64:
        try:
            contenido = base64.b64decode(certificado_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConfiguracionSIIError("El archivo del certificado llegó incompleto. Elegilo otra vez.") from exc
        clave_password = password if password is not None and password != "" else perfil.get("password", "")
        _validar(rut_limpio, clave_password, contenido)
        huella = _huella(contenido)
        for otro_id, otro in datos["perfiles"].items():
            if otro_id == identificador:
                continue
            existente = otro.get("huella")
            archivo = _archivo_perfil(otro)
            if not existente and archivo.is_file():
                existente = _huella(archivo.read_bytes())
            if existente == huella:
                raise CertificadoDuplicadoError(
                    f"Este certificado ya está subido en el perfil «{otro['nombre']}»."
                )
        archivo_final = _archivo_perfil(perfil)
        archivo_temporal = archivo_final.with_suffix(archivo_final.suffix + ".tmp")
        archivo_temporal.write_bytes(contenido)
        os.replace(archivo_temporal, archivo_final)
        perfil["huella"] = huella
        perfil["archivo"] = archivo_final.name
    elif password is not None and password != "":
        archivo_existente = _archivo_perfil(perfil)
        if not archivo_existente.is_file():
            raise ConfiguracionSIIError("No se encontró el certificado. Cargá el archivo junto con la contraseña.")
        _validar(rut_limpio, password, archivo_existente.read_bytes())

    if rut_limpio != perfil.get("rut", "").strip().upper():
        perfil.pop("gdexpress_empresas", None)
        perfil.pop("finnegans_empresas", None)
    perfil.update({"nombre": nombre_limpio, "rut": rut_limpio})
    if password is not None and password != "":
        perfil["password"] = password
    if client_id is not None:
        perfil["client_id"] = client_id.strip()
    if client_secret is not None:
        perfil["client_secret"] = client_secret
    if subtipo_codigo is not None:
        perfil["finnegans_subtipo_codigo"] = subtipo_nuevo
    if workflow_codigo is not None:
        perfil["finnegans_workflow_codigo"] = workflow_nuevo
    if condicion_pago_codigo is not None:
        perfil["finnegans_condicion_pago_codigo"] = condicion_pago_nueva
    if datos.get("activo") == identificador:
        _activar(identificador, datos)
    else:
        _escribir_perfiles(datos)
    return detalle(identificador)


def seleccionar(identificador: str) -> dict:
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if not perfil:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    try:
        _, certificado, _ = pkcs12.load_key_and_certificates(
            _archivo_perfil(perfil).read_bytes(), perfil["password"].encode("utf-8")
        )
    except Exception as exc:
        raise ConfiguracionSIIError(
            "No se pudo abrir el certificado seleccionado. Revisá el archivo y su contraseña."
        ) from exc
    if certificado is None:
        raise ConfiguracionSIIError("El archivo seleccionado no contiene un certificado digital.")
    _exigir_vigencia(certificado)
    return _activar(identificador, datos)


def eliminar(identificador: str) -> dict:
    """Quita un perfil y sus secretos locales después de limpiar sus datos de la base."""
    datos = _leer_perfiles()
    perfil = datos["perfiles"].get(identificador)
    if perfil is None:
        raise ConfiguracionSIIError("El certificado seleccionado no existe.")
    archivo = _archivo_perfil(perfil)
    anterior = datos.get("activo")
    restantes = {clave: valor for clave, valor in datos["perfiles"].items()
                 if clave != identificador}
    siguiente = next(iter(restantes), None) if anterior == identificador else anterior
    datos_nuevos = {**datos, "activo": siguiente, "perfiles": restantes}
    cambio_activo = anterior == identificador
    valores = None
    if cambio_activo:
        if siguiente:
            otro = restantes[siguiente]
            ruta = _archivo_perfil(otro)
            valores = _valores_perfil(siguiente, otro,
                                     str(ruta) if _perfiles_persistentes() else f"secrets/{ruta.name}")
        else:
            valores = dict.fromkeys(("SII_RUT", "SII_CERT_PATH", "SII_CERT_PASSWORD", "SII_PERFIL"))

    # En desarrollo .env conserva el perfil global. Si falla la escritura del JSON,
    # se devuelve .env a su valor anterior y el perfil sigue disponible para reintentar.
    if cambio_activo and not _perfiles_persistentes():
        _escribir_env({clave: valor or "" for clave, valor in valores.items()})
    try:
        _escribir_perfiles(datos_nuevos)
    except Exception:
        if cambio_activo and not _perfiles_persistentes():
            _escribir_env(_valores_perfil(anterior, perfil, f"secrets/{archivo.name}"))
        raise
    if cambio_activo:
        _configurar_proceso(valores)

    # Puede existir un archivo legado compartido por dos perfiles. En ese caso no se
    # borra mientras el otro perfil lo siga usando.
    compartido = any(_archivo_perfil(otro).name == archivo.name for otro in restantes.values())
    nombre_perfil = re.sub(r"[^a-z0-9_-]", "", identificador.lower()) or "actual"
    archivos = [
        DIRECTORIO_SECRETOS / f"sii_sesion_{nombre_perfil}.json",
        DIRECTORIO_SECRETOS / f"sii_estado_{nombre_perfil}.json",
    ]
    if nombre_perfil == "actual":
        archivos.extend((DIRECTORIO_SECRETOS / "sii_sesion.json",
                         DIRECTORIO_SECRETOS / "sii_estado.json"))
    if not compartido:
        archivos.append(archivo)
    pendientes = []
    for ruta in archivos:
        try:
            ruta.unlink(missing_ok=True)
        except OSError:
            pendientes.append(ruta.name)
    return {"activo": siguiente, "archivos_pendientes": pendientes}
