"""
Contactos de Google para el WhatsApp de la clínica.

- El administrador conecta la cuenta de Google de cada sede (o una general) con OAuth:
  el sistema NUNCA ve la contraseña; Google entrega un permiso (refresh token) que se puede revocar.
- Formato del contacto:  Nombre = nombres  |  Apellido = apellidos + historia clínica
  -> en WhatsApp se ve "Angie Viviana Zambrano Alvarez HC-LA-2193".
- Al crear o editar un paciente, se crea / actualiza su contacto en segundo plano.
- La página /google-contactos permite revisar el estado y hacer la carga masiva
  (crear los que faltan y completar nombres), con avance guardado en la base.

Variables de entorno: GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET y opcional GOOGLE_REDIRECT_URI.
Las llamadas a Google se hacen con urllib (sin dependencias nuevas).
"""
import base64
import difflib
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlmodel import Session, select

from database import engine, get_session
from models import (GoogleContactosCuenta, GoogleContactosTrabajo, GooglePacienteContacto, Paciente,
                    Sucursal, User)

router = APIRouter()

SCOPES = "openid email https://www.googleapis.com/auth/contacts"
PEOPLE = "https://people.googleapis.com/v1"
ETIQUETA = "Pacientes Healthy Dental"
NUMEROS_RELLENO = {"0999999999", "0900000000", "0000000000", "0987654321"}
_STATE_KEY = "super_secret_key_change_this_in_production"  # misma clave que los JWT del sistema
LOTE = 100           # contactos por llamada masiva
PAUSA_LOTE = 4       # segundos entre lotes (cuota de escritura de Google)


# ====================================================================== formato
def _sin_tildes(s):
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn")


def comparable(s):
    s = _sin_tildes(s).lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def limpiar(s):
    return re.sub(r"\s+", " ", (s or "")).strip()


_PARTICULAS = {"de", "del", "la", "las", "los", "y", "da", "dos", "van", "von"}


def nombre_propio(s):
    out = []
    for i, p in enumerate(limpiar(s).lower().split(" ")):
        out.append(p if (i > 0 and p in _PARTICULAS) else "-".join(x[:1].upper() + x[1:] for x in p.split("-")))
    return " ".join(out).strip()


def normalizar_hc(hc):
    return re.sub(r"\s+", "", hc or "").upper()


def clave_telefono(raw):
    """Ecuador -> '+5939XXXXXXXX'; extranjero -> '+<dígitos>'; None si no es un celular válido."""
    if not raw:
        return None
    partes = [x for x in re.split(r"[/,;]| y |\t", raw) if x.strip()]
    if len(partes) > 1:
        for x in partes:
            k = clave_telefono(x)
            if k:
                return k
        return None
    raw = raw.strip()
    internacional = raw.startswith("+") or raw.startswith("00")
    d = re.sub(r"\D", "", raw)
    if internacional and d.startswith("00"):
        d = d[2:]
    if d.startswith("593") and len(d) == 12 and d[3] == "9":
        return "+" + d
    if len(d) == 10 and d.startswith("09"):
        return "+593" + d[1:]
    if len(d) == 9 and d.startswith("9") and not internacional:
        return "+593" + d
    if internacional and 8 <= len(d) <= 15 and not d.startswith("593"):
        return "+" + d
    if not internacional and 11 <= len(d) <= 15 and d[0] != "0" and not d.startswith("593"):
        return "+" + d
    return None


def telefono_local(k):
    return "0" + k[4:] if k and k.startswith("+5939") else (k or "")


def clave_paciente(p: Paciente):
    if re.sub(r"\D", "", p.telefono or "") in NUMEROS_RELLENO:
        return None
    return clave_telefono(p.telefono or "")


def contacto_de(p: Paciente):
    """(Nombre, Apellido+HC, nombre completo) tal como se guarda en Google."""
    nombres = nombre_propio(p.nombres)
    apellido = limpiar(f"{nombre_propio(p.apellidos or '')} {normalizar_hc(p.historia_clinica)}")
    return nombres, apellido, limpiar(f"{nombres} {apellido}")


_HC_RE = re.compile(r"\b(s?hc|sch)\s*(el|la)?\s*\d+\b|\b\d+\s*(hc|h c)\b|\bhc\b")


def _sin_hc(a: str) -> str:
    return re.sub(r"\s+", " ", _HC_RE.sub(" ", a)).strip()


def parecido(nombre_actual: str, p: Paciente) -> int:
    """0-100: cuánto se parece el nombre guardado en Google al del paciente (sin contar la HC)."""
    nombres, _, _ = contacto_de(p)
    base = comparable(f"{nombres} {nombre_propio(p.apellidos or '')}")
    a = _sin_hc(comparable(nombre_actual))
    if not a:
        return 0
    palabras = set(a.split())
    cubiertas = len(palabras & set(base.split())) / len(palabras)
    return round(100 * max(difflib.SequenceMatcher(None, a, base).ratio(), cubiertas))


_VARIAS_RE = re.compile(r"\s(y|e)\s|&|/|\+", re.I)
_TITULOS = {"sr", "sra", "srta", "dr", "dra", "don", "dona", "lic", "lcda", "lcdo", "ing", "ab", "abg"}


def _tiene_nombre_de_pila(a_sin: str, p: Paciente) -> bool:
    """¿Aparece en el contacto alguno de los nombres de pila del paciente? (admite errores de tipeo)"""
    pila = [x for x in comparable(p.nombres).split() if len(x) > 2]
    if not pila:
        return True
    palabras = [x for x in a_sin.split() if x not in _TITULOS]
    return any(difflib.SequenceMatcher(None, w, n).ratio() >= 0.75 for w in palabras for n in pila)


def comparar(nombre_actual: str, p: Paciente) -> str:
    """OK | FALTA_HC | INCOMPLETO | VARIAS_PERSONAS | OTRA_PERSONA"""
    nombres, apellido, completo = contacto_de(p)
    a = comparable(nombre_actual)
    if a == comparable(completo):
        return "OK"
    base = comparable(f"{nombres} {nombre_propio(p.apellidos or '')}")
    if a == base:
        return "FALTA_HC"
    if _VARIAS_RE.search(nombre_actual or ""):
        return "VARIAS_PERSONAS"  # "Caleb Vega y Ariel Vega": reemplazarlo borraría al otro familiar
    a_sin = _sin_hc(a)
    if not a_sin or not _tiene_nombre_de_pila(a_sin, p):
        return "OTRA_PERSONA"     # "Angel Simaluiza" para "Edwin Simaluiza": probablemente un familiar
    if set(a_sin.split()) <= set(base.split()) or difflib.SequenceMatcher(None, a_sin, base).ratio() >= 0.6:
        return "INCOMPLETO"
    return "OTRA_PERSONA"


# ====================================================================== Google HTTP
class GoogleError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def _http(method, url, token=None, body=None, form=None, reintentos=4):
    headers, data = {}, None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    if form is not None:
        data, headers["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
    for intento in range(reintentos):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            txt = e.read().decode(errors="replace")
            if e.code in (429, 500, 502, 503) and intento < reintentos - 1:
                time.sleep(5 * (intento + 1) * (3 if e.code == 429 else 1))
                continue
            try:
                j = json.loads(txt)
                err = j.get("error")
                msg = err.get("message") if isinstance(err, dict) else (j.get("error_description") or err)
            except Exception:
                msg = txt[:300]
            raise GoogleError(e.code, str(msg))
        except urllib.error.URLError as e:
            if intento < reintentos - 1:
                time.sleep(3)
                continue
            raise GoogleError(0, f"Sin conexión con Google: {e.reason}")


def configurado() -> bool:
    return bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))


_tokens = {}
_tokens_lock = threading.Lock()


def _access_token(cuenta: GoogleContactosCuenta) -> str:
    with _tokens_lock:
        t = _tokens.get(cuenta.id)
        if t and t[1] > time.time() + 60:
            return t[0]
    try:
        r = _http("POST", "https://oauth2.googleapis.com/token", form={
            "client_id": os.getenv("GOOGLE_CLIENT_ID"), "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "refresh_token": cuenta.refresh_token, "grant_type": "refresh_token"})
    except GoogleError as e:
        if "invalid_grant" in str(e) or e.status in (400, 401):
            raise GoogleError(e.status, "El permiso de Google expiró o fue retirado: vuelve a conectar la cuenta.")
        raise
    with _tokens_lock:
        _tokens[cuenta.id] = (r["access_token"], time.time() + int(r.get("expires_in", 3600)))
    return r["access_token"]


def _claves_de(tels) -> set:
    """Claves de los teléfonos de un contacto: el número tal como se guardó y el corregido por Google
    (ej. +58 0424... lo guarda Google como +58 424...)."""
    out = set()
    for t in tels:
        out.add(clave_telefono(t.get("value") or ""))
        out.add(clave_telefono(t.get("canonicalForm") or ""))
    return out - {None}


def listar_contactos(token) -> list:
    out, page = [], None
    while True:
        q = {"personFields": "names,phoneNumbers", "pageSize": 1000}
        if page:
            q["pageToken"] = page
        r = _http("GET", f"{PEOPLE}/people/me/connections?" + urllib.parse.urlencode(q), token)
        for x in r.get("connections", []) or []:
            tels = x.get("phoneNumbers") or []
            claves = _claves_de(tels)
            out.append({"rn": x["resourceName"], "etag": x.get("etag"),
                        "nombre": ((x.get("names") or [{}])[0]).get("displayName", ""),
                        "tels": [t.get("value", "") for t in tels], "claves": claves})
        page = r.get("nextPageToken")
        if not page:
            return out


def _grupo(token) -> str:
    r = _http("GET", f"{PEOPLE}/contactGroups?pageSize=1000", token)
    for g in r.get("contactGroups", []) or []:
        if g.get("name") == ETIQUETA or g.get("formattedName") == ETIQUETA:
            return g["resourceName"]
    return _http("POST", f"{PEOPLE}/contactGroups", token, body={"contactGroup": {"name": ETIQUETA}})["resourceName"]


def _persona(p: Paciente, grupo: Optional[str]) -> dict:
    nombres, apellido, _ = contacto_de(p)
    body = {"names": [{"givenName": nombres, "familyName": apellido}],
            "phoneNumbers": [{"value": clave_paciente(p), "type": "mobile"}],
            "memberships": [{"contactGroupMembership": {"contactGroupResourceName": "contactGroups/myContacts"}}]}
    if grupo:
        body["memberships"].append({"contactGroupMembership": {"contactGroupResourceName": grupo}})
    return body


def _nombres_body(p: Paciente) -> list:
    nombres, apellido, _ = contacto_de(p)
    return [{"givenName": nombres, "familyName": apellido}]


# ====================================================================== cuentas / alcance
def cuenta_para_sucursal(session: Session, sucursal_id) -> Optional[GoogleContactosCuenta]:
    propia = session.exec(select(GoogleContactosCuenta).where(
        GoogleContactosCuenta.activo == True, GoogleContactosCuenta.sucursal_id == sucursal_id)).first()  # noqa: E712
    if propia:
        return propia
    return session.exec(select(GoogleContactosCuenta).where(
        GoogleContactosCuenta.activo == True, GoogleContactosCuenta.sucursal_id.is_(None))).first()  # noqa: E712


def sucursales_de_cuenta(session: Session, cuenta: GoogleContactosCuenta) -> List[int]:
    if cuenta.sucursal_id:
        return [cuenta.sucursal_id]
    con_propia = {c.sucursal_id for c in session.exec(select(GoogleContactosCuenta).where(
        GoogleContactosCuenta.activo == True, GoogleContactosCuenta.sucursal_id.is_not(None))).all()}  # noqa: E712
    return [s.id for s in session.exec(select(Sucursal)).all() if s.id not in con_propia]


def _guardar_enlace(session: Session, paciente_id, cuenta_id, estado, detalle=None, rn=None, nombre=None):
    e = session.get(GooglePacienteContacto, paciente_id) or GooglePacienteContacto(paciente_id=paciente_id)
    e.cuenta_id = cuenta_id
    e.estado = estado
    e.detalle = (detalle or "")[:500] or None
    if rn is not None:
        e.resource_name = rn
    if nombre is not None:
        e.nombre_guardado = nombre[:255]
    e.actualizado_en = datetime.now()
    session.add(e)


# ====================================================================== evaluación
def evaluar(session: Session, cuenta: GoogleContactosCuenta, contactos: list) -> dict:
    sucs = sucursales_de_cuenta(session, cuenta)
    pacientes = session.exec(select(Paciente).where(Paciente.activo == True, Paciente.sucursal_id.in_(sucs))).all()  # noqa: E712
    por_tel, sin_celular = defaultdict(list), []
    for p in pacientes:
        k = clave_paciente(p)
        if k:
            por_tel[k].append(p)
        else:
            sin_celular.append(p)
    cont_por_tel = defaultdict(list)
    for c in contactos:
        for k in c["claves"]:
            cont_por_tel[k].append(c)
    por_rn = {c["rn"]: c for c in contactos}
    enlazados = {e.paciente_id: e.resource_name for e in session.exec(select(GooglePacienteContacto).where(
        GooglePacienteContacto.resource_name.is_not(None))).all()}

    r = {"correctos": [], "actualizar": [], "revisar": [], "crear": [], "compartidos": [], "repetidos": []}
    for k, ps in por_tel.items():
        cs = list(cont_por_tel.get(k, []))
        rn_enlazado = enlazados.get(ps[0].id) if len(ps) == 1 else None
        if rn_enlazado in por_rn and por_rn[rn_enlazado] not in cs:
            cs.append(por_rn[rn_enlazado])  # su contacto ya existe aunque el número no coincida
        if len(cs) > 1:
            r["repetidos"].append({"telefono": telefono_local(k), "contactos": [c["nombre"] for c in cs]})
        if len(ps) > 1:
            r["compartidos"].append({"telefono": telefono_local(k),
                                     "pacientes": [{"id": x.id, "nombre": contacto_de(x)[2]} for x in ps],
                                     "contactos": [c["nombre"] for c in cs]})
            continue
        p = ps[0]
        completo = contacto_de(p)[2]
        if not cs:
            r["crear"].append({"paciente_id": p.id, "propuesto": completo, "telefono": telefono_local(k)})
            continue
        orden = {"OK": 0, "FALTA_HC": 1, "INCOMPLETO": 2, "VARIAS_PERSONAS": 3, "OTRA_PERSONA": 4}
        mejor = min(cs, key=lambda c: orden[comparar(c["nombre"], p)])
        motivo = comparar(mejor["nombre"], p)
        item = {"paciente_id": p.id, "actual": mejor["nombre"], "propuesto": completo,
                "telefono": telefono_local(k), "motivo": motivo, "rn": mejor["rn"],
                "parecido": 100 if motivo in ("OK", "FALTA_HC") else parecido(mejor["nombre"], p)}
        if motivo == "OK":
            r["correctos"].append(item)
            enlace = session.get(GooglePacienteContacto, p.id)
            if not enlace or enlace.resource_name != mejor["rn"] or enlace.estado != "OK":
                _guardar_enlace(session, p.id, cuenta.id, "OK", "Contacto correcto", mejor["rn"], completo)
        elif motivo in ("OTRA_PERSONA", "VARIAS_PERSONAS"):
            r["revisar"].append(item)
        else:
            r["actualizar"].append(item)
    session.commit()

    tels_pacientes = set(por_tel)
    r["resumen"] = {
        "pacientes": len(pacientes), "sin_celular": len(sin_celular),
        "contactos": len(contactos),
        "contactos_sin_paciente": sum(1 for c in contactos if not (c["claves"] & tels_pacientes)),
        "correctos": len(r["correctos"]), "actualizar": len(r["actualizar"]), "revisar": len(r["revisar"]),
        "crear": len(r["crear"]), "compartidos": len(r["compartidos"]), "repetidos": len(r["repetidos"]),
    }
    r["correctos"] = r["correctos"][:300]  # la lista completa no hace falta en pantalla
    return r


# ====================================================================== carga masiva
def _trabajo(session, trabajo_id, **cambios):
    t = session.get(GoogleContactosTrabajo, trabajo_id)
    for k, v in cambios.items():
        setattr(t, k, v)
    session.add(t)
    session.commit()
    return t


def _ejecutar_trabajo(trabajo_id: int, cuenta_id: int, crear: bool, actualizar_ids: List[int]):
    with Session(engine) as s:
        try:
            cuenta = s.get(GoogleContactosCuenta, cuenta_id)
            token = _access_token(cuenta)
            ev = evaluar(s, cuenta, listar_contactos(token))
            ids = set(actualizar_ids or [])
            a_crear = [x["paciente_id"] for x in ev["crear"]] if crear else []
            a_actualizar = [x for x in ev["actualizar"] + ev["revisar"] if x["paciente_id"] in ids]
            _trabajo(s, trabajo_id, total=len(a_crear) + len(a_actualizar))
            grupo = _grupo(token) if a_crear else None
            creados = actualizados = errores = 0
            ultimos_errores = []

            for i in range(0, len(a_crear), LOTE):
                token = _access_token(cuenta)
                lote = [s.get(Paciente, pid) for pid in a_crear[i:i + LOTE]]
                try:
                    resp = _http("POST", f"{PEOPLE}/people:batchCreateContacts", token, body={
                        "contacts": [{"contactPerson": _persona(p, grupo)} for p in lote], "readMask": "names"})
                    for p, res in zip(lote, resp.get("createdPeople", [])):
                        per = res.get("person") or {}
                        if per.get("resourceName"):
                            creados += 1
                            _guardar_enlace(s, p.id, cuenta.id, "OK", "Creado (carga masiva)",
                                            per["resourceName"], contacto_de(p)[2])
                        else:
                            errores += 1
                            msg = (res.get("status") or {}).get("message", "No se pudo crear")
                            _guardar_enlace(s, p.id, cuenta.id, "ERROR", msg)
                            ultimos_errores.append(msg)
                except GoogleError as e:
                    errores += len(lote)
                    ultimos_errores.append(str(e))
                    for p in lote:
                        _guardar_enlace(s, p.id, cuenta.id, "ERROR", str(e))
                s.commit()
                _trabajo(s, trabajo_id, creados=creados, errores=errores)
                time.sleep(PAUSA_LOTE)

            for i in range(0, len(a_actualizar), LOTE):
                token = _access_token(cuenta)
                lote = a_actualizar[i:i + LOTE]
                # etag fresco de cada contacto (obligatorio para actualizar)
                frescos = _http("GET", f"{PEOPLE}/people:batchGet?" + urllib.parse.urlencode(
                    [("resourceNames", x["rn"]) for x in lote] + [("personFields", "names")]), token)
                etags = {(r.get("person") or {}).get("resourceName"): (r.get("person") or {}).get("etag")
                         for r in frescos.get("responses", [])}
                pacientes = {x["paciente_id"]: s.get(Paciente, x["paciente_id"]) for x in lote}
                cuerpo = {x["rn"]: {"etag": etags.get(x["rn"]), "names": _nombres_body(pacientes[x["paciente_id"]])}
                          for x in lote if etags.get(x["rn"])}
                try:
                    resp = _http("POST", f"{PEOPLE}/people:batchUpdateContacts", token, body={
                        "contacts": cuerpo, "updateMask": "names", "readMask": "names"}) if cuerpo else {}
                    resultados = resp.get("updateResult", {})
                    for x in lote:
                        p = pacientes[x["paciente_id"]]
                        res = resultados.get(x["rn"]) or {}
                        if res.get("person"):
                            actualizados += 1
                            _guardar_enlace(s, p.id, cuenta.id, "OK", f"Nombre actualizado (antes: {x['actual']})",
                                            x["rn"], contacto_de(p)[2])
                        else:
                            errores += 1
                            msg = (res.get("status") or {}).get("message") or "Contacto no encontrado"
                            _guardar_enlace(s, p.id, cuenta.id, "ERROR", msg)
                            ultimos_errores.append(msg)
                except GoogleError as e:
                    errores += len(lote)
                    ultimos_errores.append(str(e))
                s.commit()
                _trabajo(s, trabajo_id, actualizados=actualizados, errores=errores)
                time.sleep(PAUSA_LOTE)

            _trabajo(s, trabajo_id, estado="TERMINADO", terminado_en=datetime.now(),
                     mensaje="; ".join(dict.fromkeys(ultimos_errores))[:2000] or None)
        except Exception as e:  # noqa: BLE001
            s.rollback()
            _trabajo(s, trabajo_id, estado="ERROR", terminado_en=datetime.now(), mensaje=str(e)[:2000])


# ====================================================================== sincronizar un paciente
def _sincronizar_paciente(paciente_id: int):
    with Session(engine) as s:
        p = s.get(Paciente, paciente_id)
        if not p or not p.activo:
            return
        cuenta = cuenta_para_sucursal(s, p.sucursal_id)
        if not cuenta:
            return
        enlace = s.get(GooglePacienteContacto, p.id)
        k = clave_paciente(p)
        nombres, apellido, completo = contacto_de(p)
        try:
            if not k:
                _guardar_enlace(s, p.id, cuenta.id, "OMITIDO", "Sin celular válido")
                return
            token = _access_token(cuenta)

            # 1) ya tiene contacto enlazado -> actualizarlo
            if enlace and enlace.resource_name and enlace.cuenta_id == cuenta.id:
                try:
                    per = _http("GET", f"{PEOPLE}/{enlace.resource_name}?personFields=names,phoneNumbers", token)
                except GoogleError as e:
                    if e.status != 404:
                        raise
                    per = None  # lo borraron en Google: se vuelve a buscar / crear
                if per:
                    tels = per.get("phoneNumbers") or []
                    claves = _claves_de(tels)
                    campos, body = ["names"], {"etag": per["etag"], "names": _nombres_body(p)}
                    if k not in claves:
                        nuevos = [] if len(tels) <= 1 else [{"value": t.get("value"), "type": t.get("type", "")} for t in tels]
                        body["phoneNumbers"] = nuevos + [{"value": k, "type": "mobile"}]
                        campos.append("phoneNumbers")
                    actual = ((per.get("names") or [{}])[0]).get("displayName", "")
                    if comparable(actual) != comparable(completo) or "phoneNumbers" in campos:
                        _http("PATCH", f"{PEOPLE}/{enlace.resource_name}:updateContact?updatePersonFields="
                              + ",".join(campos), token, body=body)
                        _guardar_enlace(s, p.id, cuenta.id, "OK", "Contacto actualizado", enlace.resource_name, completo)
                    else:
                        _guardar_enlace(s, p.id, cuenta.id, "OK", "Sin cambios", enlace.resource_name, completo)
                    return

            # 2) el número lo usa otro paciente -> no se toca (decisión manual)
            sucs = sucursales_de_cuenta(s, cuenta)
            candidatos = s.exec(select(Paciente).where(
                Paciente.activo == True, Paciente.id != p.id, Paciente.sucursal_id.in_(sucs),  # noqa: E712
                Paciente.telefono.like(f"%{k[-6:]}%"))).all()
            otros = [x for x in candidatos if clave_paciente(x) == k]
            if otros:
                nombres_otros = ", ".join(contacto_de(x)[2] for x in otros[:3])
                _guardar_enlace(s, p.id, cuenta.id, "OMITIDO", f"Número compartido con {nombres_otros}")
                return

            # 3) ya existe un contacto con ese número -> enlazar / completar el nombre
            existentes = [c for c in listar_contactos(token) if k in c["claves"]]
            if existentes:
                orden = {"OK": 0, "FALTA_HC": 1, "INCOMPLETO": 2, "VARIAS_PERSONAS": 3, "OTRA_PERSONA": 4}
                mejor = min(existentes, key=lambda c: orden[comparar(c["nombre"], p)])
                motivo = comparar(mejor["nombre"], p)
                if motivo in ("OTRA_PERSONA", "VARIAS_PERSONAS"):
                    _guardar_enlace(s, p.id, cuenta.id, "OMITIDO",
                                    f"El número ya está guardado como '{mejor['nombre']}' (revisar)")
                    return
                if motivo != "OK":
                    _http("PATCH", f"{PEOPLE}/{mejor['rn']}:updateContact?updatePersonFields=names", token,
                          body={"etag": mejor["etag"], "names": _nombres_body(p)})
                _guardar_enlace(s, p.id, cuenta.id, "OK",
                                "Contacto existente enlazado" + ("" if motivo == "OK" else f" (antes: {mejor['nombre']})"),
                                mejor["rn"], completo)
                return

            # 4) crear
            per = _http("POST", f"{PEOPLE}/people:createContact?personFields=names", token,
                        body=_persona(p, _grupo(token)))
            _guardar_enlace(s, p.id, cuenta.id, "OK", "Contacto creado", per["resourceName"], completo)
        except Exception as e:  # noqa: BLE001
            s.rollback()
            _guardar_enlace(s, p.id, cuenta.id, "ERROR", str(e))
        finally:
            s.commit()


def programar_sync(paciente_id: Optional[int]):
    """Llamar después de guardar un paciente. No bloquea ni falla nunca."""
    if not paciente_id or not configurado():
        return

    def correr():
        try:
            _sincronizar_paciente(paciente_id)
        except Exception as e:  # noqa: BLE001
            print(f"[google_contactos] paciente {paciente_id}: {e}")

    threading.Thread(target=correr, daemon=True).start()


# ====================================================================== API
def _admin(request: Request, session: Session = Depends(get_session)) -> User:
    from inventario_router import _get_current_user_from_request
    u = _get_current_user_from_request(request, session)
    if u.role != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador")
    return u


def _redirect_uri(request: Request) -> str:
    if os.getenv("GOOGLE_REDIRECT_URI"):
        return os.getenv("GOOGLE_REDIRECT_URI")
    base = str(request.base_url).rstrip("/")
    if not re.search(r"//(localhost|127\.0\.0\.1)", base):
        base = re.sub(r"^http://", "https://", base)
    return base + "/google-contactos/callback"


def _cuenta_json(c: Optional[GoogleContactosCuenta]):
    if not c:
        return None
    return {"id": c.id, "email": c.email, "conectado_por": c.conectado_por,
            "conectado_en": c.conectado_en.isoformat() if c.conectado_en else None}


def _trabajo_json(t: Optional[GoogleContactosTrabajo]):
    if not t:
        return None
    return {"id": t.id, "cuenta_id": t.cuenta_id, "estado": t.estado, "total": t.total, "creados": t.creados,
            "actualizados": t.actualizados, "errores": t.errores, "mensaje": t.mensaje,
            "iniciado_por": t.iniciado_por, "iniciado_en": t.iniciado_en.isoformat() if t.iniciado_en else None,
            "terminado_en": t.terminado_en.isoformat() if t.terminado_en else None}


@router.get("/google-contactos", response_class=HTMLResponse)
def pagina():
    return FileResponse("static/google_contactos.html")


@router.get("/privacidad", response_class=HTMLResponse)
def privacidad():
    """Página pública exigida por Google para la pantalla de consentimiento de OAuth."""
    return FileResponse("static/privacidad.html")


@router.get("/api/google-contactos/estado")
def estado(request: Request, session: Session = Depends(get_session), user: User = Depends(_admin)):
    cuentas = session.exec(select(GoogleContactosCuenta).where(GoogleContactosCuenta.activo == True)).all()  # noqa: E712
    general = next((c for c in cuentas if c.sucursal_id is None), None)
    sucursales = []
    for s in session.exec(select(Sucursal).order_by(Sucursal.id)).all():
        propia = next((c for c in cuentas if c.sucursal_id == s.id), None)
        sucursales.append({"id": s.id, "nombre": (s.nombre or "").strip(), "cuenta": _cuenta_json(propia),
                           "usa_general": bool(not propia and general)})
    trabajos = {}
    for c in cuentas:
        t = session.exec(select(GoogleContactosTrabajo).where(GoogleContactosTrabajo.cuenta_id == c.id)
                         .order_by(GoogleContactosTrabajo.id.desc())).first()
        trabajos[c.id] = _trabajo_json(t)
    pendientes = session.exec(select(GooglePacienteContacto, Paciente)
                              .join(Paciente, Paciente.id == GooglePacienteContacto.paciente_id)
                              .where(GooglePacienteContacto.estado.in_(["OMITIDO", "ERROR"]))
                              .order_by(GooglePacienteContacto.actualizado_en.desc()).limit(300)).all()
    return {
        "configurado": configurado(),
        "redirect_uri": _redirect_uri(request),
        "general": _cuenta_json(general),
        "sucursales": sucursales,
        "trabajos": trabajos,
        "pendientes": [{"paciente_id": p.id, "paciente": contacto_de(p)[2], "telefono": p.telefono,
                        "estado": e.estado, "detalle": e.detalle,
                        "fecha": e.actualizado_en.isoformat() if e.actualizado_en else None}
                       for e, p in pendientes],
    }


@router.get("/api/google-contactos/conectar")
def conectar(request: Request, sucursal_id: Optional[int] = None, user: User = Depends(_admin)):
    if not configurado():
        raise HTTPException(400, "Falta configurar GOOGLE_CLIENT_ID y GOOGLE_CLIENT_SECRET en Railway.")
    state = jwt.encode({"t": "gcontactos", "u": user.username, "s": sucursal_id or None,
                        "exp": datetime.utcnow() + timedelta(minutes=15)}, _STATE_KEY, algorithm="HS256")
    q = {"client_id": os.getenv("GOOGLE_CLIENT_ID"), "redirect_uri": _redirect_uri(request),
         "response_type": "code", "scope": SCOPES, "access_type": "offline", "prompt": "consent select_account",
         "include_granted_scopes": "true", "state": state}
    return {"url": "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(q)}


@router.get("/google-contactos/callback")
def callback(request: Request, code: Optional[str] = None, state: Optional[str] = None,
             error: Optional[str] = None, session: Session = Depends(get_session)):
    def volver(**q):
        return RedirectResponse("/google-contactos?" + urllib.parse.urlencode(q))

    if error:
        return volver(error="Google no dio el permiso: " + error)
    try:
        datos = jwt.decode(state or "", _STATE_KEY, algorithms=["HS256"])
        assert datos.get("t") == "gcontactos"
    except (JWTError, AssertionError):
        return volver(error="El enlace de conexión expiró. Vuelve a pulsar Conectar.")
    try:
        tok = _http("POST", "https://oauth2.googleapis.com/token", form={
            "code": code, "client_id": os.getenv("GOOGLE_CLIENT_ID"),
            "client_secret": os.getenv("GOOGLE_CLIENT_SECRET"),
            "redirect_uri": _redirect_uri(request), "grant_type": "authorization_code"})
    except GoogleError as e:
        return volver(error=f"No se pudo completar la conexión: {e}")
    if "https://www.googleapis.com/auth/contacts" not in (tok.get("scope") or ""):
        return volver(error="No se marcó el permiso de Contactos. Vuelve a conectar y acepta todos los permisos.")
    if not tok.get("refresh_token"):
        return volver(error="Google no entregó el permiso permanente. Vuelve a intentar.")
    email = ""
    try:
        payload = tok.get("id_token", "").split(".")[1]
        email = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email", "")
    except Exception:  # noqa: BLE001
        pass

    sucursal_id = datos.get("s")
    existente = session.exec(select(GoogleContactosCuenta).where(
        GoogleContactosCuenta.activo == True,  # noqa: E712
        GoogleContactosCuenta.sucursal_id == sucursal_id if sucursal_id else GoogleContactosCuenta.sucursal_id.is_(None))).first()
    cuenta = existente or GoogleContactosCuenta(sucursal_id=sucursal_id, refresh_token="")
    cuenta.refresh_token = tok["refresh_token"]
    cuenta.email = email
    cuenta.conectado_por = datos.get("u")
    cuenta.conectado_en = datetime.now()
    session.add(cuenta)
    session.commit()
    with _tokens_lock:
        _tokens.pop(cuenta.id, None)
    return volver(conectado=email or "1")


@router.post("/api/google-contactos/{cuenta_id}/desconectar")
def desconectar(cuenta_id: int, session: Session = Depends(get_session), user: User = Depends(_admin)):
    c = session.get(GoogleContactosCuenta, cuenta_id)
    if not c or not c.activo:
        raise HTTPException(404, "Cuenta no encontrada")
    try:
        _http("POST", "https://oauth2.googleapis.com/revoke", form={"token": c.refresh_token}, reintentos=1)
    except GoogleError:
        pass  # si ya estaba revocado no importa
    c.activo = False
    c.refresh_token = ""
    session.add(c)
    session.commit()
    with _tokens_lock:
        _tokens.pop(cuenta_id, None)
    return {"ok": True}


def _cuenta_activa(session, cuenta_id) -> GoogleContactosCuenta:
    c = session.get(GoogleContactosCuenta, cuenta_id)
    if not c or not c.activo:
        raise HTTPException(404, "Cuenta no conectada")
    return c


@router.post("/api/google-contactos/{cuenta_id}/evaluar")
def api_evaluar(cuenta_id: int, session: Session = Depends(get_session), user: User = Depends(_admin)):
    c = _cuenta_activa(session, cuenta_id)
    try:
        return evaluar(session, c, listar_contactos(_access_token(c)))
    except GoogleError as e:
        raise HTTPException(502, f"Google: {e}")


class AplicarIn(BaseModel):
    crear: bool = False
    actualizar_ids: List[int] = []


@router.post("/api/google-contactos/{cuenta_id}/aplicar")
def api_aplicar(cuenta_id: int, data: AplicarIn, session: Session = Depends(get_session), user: User = Depends(_admin)):
    _cuenta_activa(session, cuenta_id)
    en_curso = session.exec(select(GoogleContactosTrabajo).where(
        GoogleContactosTrabajo.cuenta_id == cuenta_id, GoogleContactosTrabajo.estado == "EN_CURSO",
        GoogleContactosTrabajo.iniciado_en > datetime.now() - timedelta(hours=2))).first()
    if en_curso:
        raise HTTPException(409, "Ya hay una carga en curso para esta cuenta. Espera a que termine.")
    if not data.crear and not data.actualizar_ids:
        raise HTTPException(400, "No hay nada seleccionado.")
    t = GoogleContactosTrabajo(cuenta_id=cuenta_id, iniciado_por=user.username)
    session.add(t)
    session.commit()
    session.refresh(t)
    threading.Thread(target=_ejecutar_trabajo, args=(t.id, cuenta_id, data.crear, data.actualizar_ids),
                     daemon=True).start()
    return _trabajo_json(t)


@router.get("/api/google-contactos/trabajos/{trabajo_id}")
def api_trabajo(trabajo_id: int, session: Session = Depends(get_session), user: User = Depends(_admin)):
    t = session.get(GoogleContactosTrabajo, trabajo_id)
    if not t:
        raise HTTPException(404, "No encontrado")
    return _trabajo_json(t)


@router.post("/api/google-contactos/reintentar/{paciente_id}")
def api_reintentar(paciente_id: int, user: User = Depends(_admin)):
    if not configurado():
        raise HTTPException(400, "Google no está configurado")
    programar_sync(paciente_id)
    return {"ok": True}
