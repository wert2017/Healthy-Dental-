"""
Bitácora general de auditoría.

Registra automáticamente, para TODAS las tablas, cada creación, modificación y
eliminación hecha a través del ORM (endpoints, routers y panel de Administración),
con el usuario que la hizo, la ruta, la IP y los valores anteriores/nuevos.
También registra sentencias SQL masivas (UPDATE/DELETE/INSERT ejecutadas con text()).

Cómo se identifica al usuario:
  - BitacoraMiddleware lee el token (cabecera Authorization o cookie access_token)
    de cada petición y guarda el actor en un ContextVar.
  - get_current_user (main.py) completa el id del usuario con marcar_usuario().
  - Si no hay usuario (webhooks, tareas internas) se registra como "sistema".
"""
import json
from contextvars import ContextVar
from datetime import datetime, date, time
from decimal import Decimal
from http.cookies import SimpleCookie
from typing import Optional

from sqlalchemy import event, inspect as sa_inspect, select
from sqlalchemy.sql.elements import TextClause
from sqlalchemy.orm import Session as SASession

from models import BitacoraAuditoria, User

TABLA_BITACORA = BitacoraAuditoria.__table__

# Tablas que no se registran (la propia bitácora y latidos automáticos del teléfono)
TABLAS_EXCLUIDAS = {"bitacora_auditoria", "deuna_heartbeat", "notificacion",
                    "google_paciente_contacto", "google_contactos_trabajo"}
# Tablas de las que solo se registra la eliminación (su creación ya es un log en sí)
TABLAS_SOLO_ELIMINAR = {"auditoriaatencion"}
# Campos cuyo valor nunca se guarda
CAMPOS_OCULTOS = {"hashed_password", "refresh_token"}

_actor: ContextVar[Optional[dict]] = ContextVar("bitacora_actor", default=None)


# ---------------------------------------------------------------- actor
def actor_actual() -> dict:
    return _actor.get() or {}


def marcar_usuario(user) -> None:
    """Llamado desde get_current_user: fija id/usuario/sucursal del actor de la petición."""
    actor = _actor.get()
    if actor is None or user is None:
        return
    actor["usuario_id"] = getattr(user, "id", None)
    actor["usuario"] = getattr(user, "username", None)
    if getattr(user, "sucursal_id", None):
        actor["sucursal_id"] = user.sucursal_id


class BitacoraMiddleware:
    """Middleware ASGI: identifica al usuario de cada petición a partir de su token."""

    def __init__(self, app, secret_key: str, algorithm: str):
        self.app = app
        self.secret_key = secret_key
        self.algorithm = algorithm

    def _leer_token(self, headers: dict) -> Optional[str]:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
            if tok and tok not in ("null", "undefined"):
                return tok
        cookie_raw = headers.get("cookie")
        if cookie_raw:
            try:
                c = SimpleCookie()
                c.load(cookie_raw)
                for k in ("access_token", "token"):
                    if k in c and c[k].value:
                        return c[k].value
            except Exception:
                pass
        return None

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        ip = (headers.get("x-forwarded-for", "").split(",")[0].strip()
              or (scope.get("client") or [None])[0])
        actor = {
            "usuario_id": None,
            "usuario": None,
            "sucursal_id": None,
            "ruta": f"{scope.get('method', '')} {scope.get('path', '')}"[:255],
            "ip": (ip or "")[:64] or None,
        }
        token = self._leer_token(headers)
        if token:
            try:
                from jose import jwt
                payload = jwt.decode(token, self.secret_key, algorithms=[self.algorithm],
                                     options={"verify_exp": False})
                actor["usuario"] = payload.get("sub")
                actor["sucursal_id"] = payload.get("sucursal_id")
            except Exception:
                pass

        ctx_token = _actor.set(actor)
        try:
            await self.app(scope, receive, send)
        finally:
            _actor.reset(ctx_token)


# ---------------------------------------------------------------- serialización
def _valor(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, (date, time)):
        return v.isoformat()
    return str(v)


def _columnas(state):
    return [a.key for a in state.mapper.column_attrs]


def _id_registro(state, dic):
    try:
        if state.identity:
            return ",".join(str(x) for x in state.identity)[:60]
    except Exception:
        pass
    pk = [c.key for c in state.mapper.primary_key if hasattr(c, "key")]
    vals = [dic.get(k) for k in pk if dic.get(k) is not None]
    return ",".join(str(x) for x in vals)[:60] if vals else None


def _snapshot(state):
    dic = state.dict
    out = {}
    for k in _columnas(state):
        if k in dic:
            out[k] = "***" if k in CAMPOS_OCULTOS else _valor(dic[k])
    return out


def _diferencias(state):
    out = {}
    for k in _columnas(state):
        hist = state.attrs[k].history
        if not hist.has_changes():
            continue
        antes = hist.deleted[0] if hist.deleted else None
        despues = hist.added[0] if hist.added else None
        if _valor(antes) == _valor(despues):
            continue
        if k in CAMPOS_OCULTOS:
            out[k] = ["***", "*** (cambiada)"]
        else:
            out[k] = [_valor(antes), _valor(despues)]
    return out


def _resolver_usuario_id(connection, actor):
    if actor.get("usuario_id") or not actor.get("usuario"):
        return actor.get("usuario_id")
    try:
        uid = connection.execute(
            select(User.__table__.c.id).where(User.__table__.c.username == actor["usuario"])
        ).scalar()
        actor["usuario_id"] = uid
        return uid
    except Exception:
        return None


def _corta(v, n):
    return None if v is None else str(v)[:n]


def _entero(v):
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _fila(actor, accion, tabla, registro_id, cambios, sucursal_fallback=None):
    # Longitudes recortadas a las columnas para que el INSERT nunca falle
    # (en PostgreSQL un INSERT fallido abortaría la transacción del usuario).
    return {
        "fecha": datetime.now(),
        "usuario_id": _entero(actor.get("usuario_id")),
        "usuario": _corta(actor.get("usuario") or "sistema", 100),
        "sucursal_id": _entero(actor.get("sucursal_id")) or _entero(sucursal_fallback),
        "accion": _corta(accion, 20),
        "tabla": _corta(tabla, 60),
        "registro_id": _corta(registro_id, 60),
        "cambios": json.dumps(cambios, ensure_ascii=False, default=str) if cambios is not None else None,
        "ruta": _corta(actor.get("ruta"), 255),
        "ip": _corta(actor.get("ip"), 64),
    }


# ---------------------------------------------------------------- eventos ORM
@event.listens_for(SASession, "after_flush")
def _registrar_flush(session, flush_context):
    if session.info.get("bitacora_desactivada"):
        return
    try:
        actor = actor_actual()
        filas = []

        for obj in list(session.new):
            state = sa_inspect(obj)
            tabla = state.mapper.local_table.name
            if tabla in TABLAS_EXCLUIDAS or tabla in TABLAS_SOLO_ELIMINAR:
                continue
            snap = _snapshot(state)
            filas.append(_fila(actor, "CREAR", tabla, _id_registro(state, state.dict), snap, snap.get("sucursal_id")))

        for obj in list(session.dirty):
            state = sa_inspect(obj)
            tabla = state.mapper.local_table.name
            if tabla in TABLAS_EXCLUIDAS or tabla in TABLAS_SOLO_ELIMINAR:
                continue
            if obj in session.deleted:
                continue
            dif = _diferencias(state)
            if not dif:
                continue
            # get_current_user copia en el usuario la clínica del token (cambio de sesión,
            # no una edición real): no se registra como "modificó usuario".
            if tabla == "user" and set(dif) == {"sucursal_id"} and \
                    str(state.dict.get("username")) == str(actor.get("usuario")):
                continue
            filas.append(_fila(actor, "MODIFICAR", tabla, _id_registro(state, state.dict), dif,
                               _valor(state.dict.get("sucursal_id"))))

        for obj in list(session.deleted):
            state = sa_inspect(obj)
            tabla = state.mapper.local_table.name
            if tabla in TABLAS_EXCLUIDAS:
                continue
            snap = _snapshot(state)
            filas.append(_fila(actor, "ELIMINAR", tabla, _id_registro(state, state.dict), snap, snap.get("sucursal_id")))

        if filas:
            conn = session.connection()
            uid = _resolver_usuario_id(conn, actor)
            for f in filas:
                f["usuario_id"] = uid
            conn.execute(TABLA_BITACORA.insert(), filas)
    except Exception as e:  # la bitácora nunca debe romper la operación del usuario
        print(f"[bitacora] error registrando flush: {e}")


@event.listens_for(SASession, "do_orm_execute")
def _registrar_sql_masivo(orm_execute_state):
    """UPDATE/DELETE/INSERT masivos (session.exec(text(...)), update(), delete())."""
    session = orm_execute_state.session
    if session.info.get("bitacora_desactivada"):
        return
    try:
        stmt = orm_execute_state.statement
        if orm_execute_state.is_select:
            return
        if orm_execute_state.is_update or orm_execute_state.is_delete:
            sql = str(stmt).strip()
        elif isinstance(stmt, TextClause):
            sql = stmt.text.strip()
            primera = sql.split(None, 1)[0].upper() if sql else ""
            if primera not in ("UPDATE", "DELETE", "INSERT", "TRUNCATE", "ALTER", "DROP"):
                return
        else:
            return
        if "bitacora_auditoria" in sql:
            return
        actor = actor_actual()
        conn = session.connection()
        uid = _resolver_usuario_id(conn, actor)
        params = orm_execute_state.parameters
        fila = _fila(actor, "SQL", None, None, {"sql": sql[:4000], "parametros": _valor(params) if params else None})
        fila["usuario_id"] = uid
        conn.execute(TABLA_BITACORA.insert(), [fila])
    except Exception as e:
        print(f"[bitacora] error registrando SQL masivo: {e}")


# ---------------------------------------------------------------- eventos manuales
def registrar_evento(connection_or_session, accion: str, detalle: dict, usuario: Optional[str] = None,
                     usuario_id: Optional[int] = None, sucursal_id: Optional[int] = None,
                     tabla: Optional[str] = None, registro_id: Optional[str] = None):
    """Registra un evento que no es un cambio de datos (p. ej. inicio de sesión)."""
    try:
        actor = dict(actor_actual())
        if usuario is not None:
            actor["usuario"] = usuario
        if usuario_id is not None:
            actor["usuario_id"] = usuario_id
        if sucursal_id is not None:
            actor["sucursal_id"] = sucursal_id
        fila = _fila(actor, accion, tabla, registro_id, detalle)
        conn = connection_or_session.connection() if hasattr(connection_or_session, "connection") else connection_or_session
        conn.execute(TABLA_BITACORA.insert(), [fila])
    except Exception as e:
        print(f"[bitacora] error registrando evento {accion}: {e}")
