"""
Tareas (requerimientos) y mensajes internos entre usuarios, con avisos para la campana.

- Cualquier usuario puede asignar tareas y enviar mensajes a cualquier otro usuario.
- El administrador ve todas las tareas.
- Los recordatorios y avisos de vencimiento se generan cuando el usuario consulta
  sus avisos (/api/avisos, cada ~30 s desde la campana): no requiere procesos en segundo plano.
"""
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlmodel import Session, select

from database import get_session
from models import (MensajeInterno, Notificacion, Paciente, Sucursal, Tarea, TareaAsignado,
                    TareaComentario, User, Doctor)

router = APIRouter()

PRIORIDADES = ("NORMAL", "ALTA", "URGENTE")
ESTADOS_ASIGNADO = ("PENDIENTE", "EN_PROCESO", "COMPLETADA", "RECHAZADA")
ESTADO_LABEL = {"PENDIENTE": "Pendiente", "EN_PROCESO": "En proceso", "COMPLETADA": "Completada",
                "RECHAZADA": "Rechazada", "CANCELADA": "Cancelada"}


def _usuario(request: Request, session: Session = Depends(get_session)) -> User:
    from inventario_router import _get_current_user_from_request
    return _get_current_user_from_request(request, session)


# ------------------------------------------------------------------ helpers
def _nombre(u: Optional[User], session: Session) -> str:
    if not u:
        return "—"
    if u.doctor_id:
        d = session.get(Doctor, u.doctor_id)
        if d:
            return f"Dr(a). {d.nombres} {d.apellidos or ''}".strip()
    return u.username


def _mapa_usuarios(session: Session) -> dict:
    users = session.exec(select(User)).all()
    docs = {d.id: d for d in session.exec(select(Doctor)).all()}
    out = {}
    for u in users:
        nombre = u.username
        if u.doctor_id and u.doctor_id in docs:
            d = docs[u.doctor_id]
            nombre = f"Dr(a). {d.nombres} {d.apellidos or ''}".strip()
        out[u.id] = {"id": u.id, "username": u.username, "nombre": nombre, "role": u.role, "sucursal_id": u.sucursal_id,
                     "activo": bool(getattr(u, "activo", True))}
    return out


def _notificar(session: Session, usuario_id: int, tipo: str, titulo: str, texto: Optional[str] = None,
               tarea_id: Optional[int] = None, de_usuario_id: Optional[int] = None):
    session.add(Notificacion(usuario_id=usuario_id, tipo=tipo, titulo=titulo[:200],
                             texto=(texto or "")[:500] or None, tarea_id=tarea_id, de_usuario_id=de_usuario_id))


def _estado_general(tarea: Tarea, asignados: List[TareaAsignado]) -> str:
    if tarea.cancelada:
        return "CANCELADA"
    estados = {a.estado for a in asignados}
    if not estados:
        return "PENDIENTE"
    if estados <= {"COMPLETADA"}:
        return "COMPLETADA"
    if estados <= {"COMPLETADA", "RECHAZADA"}:
        return "RECHAZADA" if "COMPLETADA" not in estados else "COMPLETADA"
    if "EN_PROCESO" in estados or "COMPLETADA" in estados:
        return "EN_PROCESO"
    return "PENDIENTE"


def _puede_ver(tarea: Tarea, user: User, asignados: List[TareaAsignado]) -> bool:
    return user.role == "admin" or tarea.creador_id == user.id or any(a.usuario_id == user.id for a in asignados)


def _serializar(tarea: Tarea, asignados: List[TareaAsignado], usuarios: dict, session: Session,
                user: User, n_comentarios: int = 0) -> dict:
    estado = _estado_general(tarea, asignados)
    mio = next((a for a in asignados if a.usuario_id == user.id), None)
    abierta = estado in ("PENDIENTE", "EN_PROCESO")
    paciente = session.get(Paciente, tarea.paciente_id) if tarea.paciente_id else None
    return {
        "id": tarea.id,
        "titulo": tarea.titulo,
        "descripcion": tarea.descripcion,
        "prioridad": tarea.prioridad,
        "fecha_limite": tarea.fecha_limite.isoformat(timespec="minutes") if tarea.fecha_limite else None,
        "recordatorio_min": tarea.recordatorio_min,
        "vencida": bool(abierta and tarea.fecha_limite and tarea.fecha_limite < datetime.now()),
        "estado": estado,
        "estado_label": ESTADO_LABEL.get(estado, estado),
        "cancelada": tarea.cancelada,
        "creador": usuarios.get(tarea.creador_id),
        "es_creador": tarea.creador_id == user.id,
        "mi_estado": mio.estado if mio else None,
        "asignados": [{
            **(usuarios.get(a.usuario_id) or {"id": a.usuario_id, "nombre": "?"}),
            "estado": a.estado, "estado_label": ESTADO_LABEL.get(a.estado, a.estado), "motivo": a.motivo,
            "visto_en": a.visto_en.isoformat(timespec="minutes") if a.visto_en else None,
            "actualizado_en": a.actualizado_en.isoformat(timespec="minutes") if a.actualizado_en else None,
        } for a in asignados],
        "paciente": {"id": paciente.id, "nombre": f"{paciente.nombres} {paciente.apellidos or ''}".strip(),
                     "historia_clinica": paciente.historia_clinica, "telefono": paciente.telefono} if paciente else None,
        "sucursal_id": tarea.sucursal_id,
        "creado_en": tarea.creado_en.isoformat(timespec="minutes"),
        "actualizado_en": tarea.actualizado_en.isoformat(timespec="minutes") if tarea.actualizado_en else None,
        "comentarios": n_comentarios,
    }


def _cargar(session: Session, tarea_id: int, user: User):
    tarea = session.get(Tarea, tarea_id)
    if not tarea:
        raise HTTPException(status_code=404, detail="Tarea no encontrada")
    asignados = session.exec(select(TareaAsignado).where(TareaAsignado.tarea_id == tarea_id)).all()
    if not _puede_ver(tarea, user, asignados):
        raise HTTPException(status_code=403, detail="No tienes acceso a esta tarea")
    return tarea, asignados


def _parse_fecha(valor: Optional[str]) -> Optional[datetime]:
    if not valor:
        return None
    try:
        return datetime.fromisoformat(valor.replace("Z", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha límite inválida")


def _fmt_fecha(dt: Optional[datetime]) -> str:
    return dt.strftime("%d/%m/%Y %H:%M") if dt else ""


# ------------------------------------------------------------------ páginas
@router.get("/tareas", response_class=HTMLResponse)
def tareas_page():
    response = FileResponse("static/tareas.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


# ------------------------------------------------------------------ equipo
@router.get("/api/equipo")
def listar_equipo(session: Session = Depends(get_session), user: User = Depends(_usuario)):
    """Usuarios a quienes se puede asignar tareas o enviar mensajes."""
    sucursales = {s.id: s.nombre for s in session.exec(select(Sucursal)).all()}
    out = []
    for u in _mapa_usuarios(session).values():
        if not u["activo"]:
            continue  # deshabilitados no aparecen para asignar tareas ni escribir
        out.append({**u, "sucursal": sucursales.get(u["sucursal_id"], ""), "soy_yo": u["id"] == user.id})
    return sorted(out, key=lambda x: (x["soy_yo"], x["nombre"].lower()))


# ------------------------------------------------------------------ tareas
class TareaIn(BaseModel):
    titulo: str
    descripcion: Optional[str] = None
    asignados: List[int] = []
    prioridad: str = "NORMAL"
    fecha_limite: Optional[str] = None
    recordatorio_min: Optional[int] = None
    paciente_id: Optional[int] = None


@router.post("/api/tareas")
def crear_tarea(data: TareaIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    titulo = (data.titulo or "").strip()
    if not titulo:
        raise HTTPException(status_code=400, detail="El título es obligatorio")
    ids = sorted(set(data.asignados))
    if not ids:
        raise HTTPException(status_code=400, detail="Asigna la tarea al menos a una persona")
    existentes = session.exec(select(User.id).where(User.id.in_(ids), User.activo == True)).all()  # noqa: E712
    if len(existentes) != len(ids):
        raise HTTPException(status_code=400, detail="Alguna persona seleccionada no existe o está deshabilitada")
    if data.prioridad not in PRIORIDADES:
        raise HTTPException(status_code=400, detail="Prioridad inválida")
    if data.paciente_id and not session.get(Paciente, data.paciente_id):
        raise HTTPException(status_code=400, detail="Paciente no encontrado")

    tarea = Tarea(titulo=titulo[:200], descripcion=(data.descripcion or "").strip() or None, creador_id=user.id,
                  prioridad=data.prioridad, fecha_limite=_parse_fecha(data.fecha_limite),
                  recordatorio_min=data.recordatorio_min if data.recordatorio_min and data.recordatorio_min > 0 else None,
                  paciente_id=data.paciente_id, sucursal_id=user.sucursal_id)
    session.add(tarea)
    session.flush()
    remitente = _nombre(user, session)
    for uid in ids:
        session.add(TareaAsignado(tarea_id=tarea.id, usuario_id=uid))
        if uid != user.id:
            vence = f" · Vence {_fmt_fecha(tarea.fecha_limite)}" if tarea.fecha_limite else ""
            _notificar(session, uid, "TAREA_NUEVA", f"Nueva tarea de {remitente}", f"{tarea.titulo}{vence}",
                       tarea_id=tarea.id, de_usuario_id=user.id)
    session.commit()
    return {"id": tarea.id}


@router.get("/api/tareas")
def listar_tareas(bandeja: str = "recibidas", estado: str = "abiertas",
                  session: Session = Depends(get_session), user: User = Depends(_usuario)):
    q = select(Tarea)
    if bandeja == "recibidas":
        q = q.where(Tarea.id.in_(select(TareaAsignado.tarea_id).where(TareaAsignado.usuario_id == user.id)))
    elif bandeja == "enviadas":
        q = q.where(Tarea.creador_id == user.id)
    elif bandeja == "todas":
        if user.role != "admin":
            raise HTTPException(status_code=403, detail="Solo el administrador ve todas las tareas")
    else:
        raise HTTPException(status_code=400, detail="Bandeja inválida")

    tareas = session.exec(q.order_by(Tarea.creado_en.desc()).limit(500)).all()
    ids = [t.id for t in tareas]
    asig = {}
    ncom = {}
    if ids:
        for a in session.exec(select(TareaAsignado).where(TareaAsignado.tarea_id.in_(ids))).all():
            asig.setdefault(a.tarea_id, []).append(a)
        for tid, n in session.exec(select(TareaComentario.tarea_id, func.count()).where(
                TareaComentario.tarea_id.in_(ids)).group_by(TareaComentario.tarea_id)).all():
            ncom[tid] = n
    usuarios = _mapa_usuarios(session)
    out = []
    for t in tareas:
        item = _serializar(t, asig.get(t.id, []), usuarios, session, user, ncom.get(t.id, 0))
        if bandeja == "recibidas":
            # en "recibidas" cuenta el estado propio, no el general
            abierta = (item["mi_estado"] in ("PENDIENTE", "EN_PROCESO")) and not t.cancelada
        else:
            abierta = item["estado"] in ("PENDIENTE", "EN_PROCESO")
        if estado == "abiertas" and not abierta:
            continue
        if estado == "cerradas" and abierta:
            continue
        out.append(item)

    def orden(x):
        sin_fecha = x["fecha_limite"] is None
        return (not x["vencida"], {"URGENTE": 0, "ALTA": 1, "NORMAL": 2}.get(x["prioridad"], 3), sin_fecha, x["fecha_limite"] or "")
    if estado == "abiertas":
        out.sort(key=orden)
    return out


@router.get("/api/tareas/{tarea_id}")
def detalle_tarea(tarea_id: int, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    tarea, asignados = _cargar(session, tarea_id, user)
    ahora = datetime.now()
    for a in asignados:
        if a.usuario_id == user.id and not a.visto_en:
            a.visto_en = ahora
            session.add(a)
    for n in session.exec(select(Notificacion).where(Notificacion.usuario_id == user.id,
                                                     Notificacion.tarea_id == tarea_id,
                                                     Notificacion.leida_en == None)).all():  # noqa: E711
        n.leida_en = ahora
        n.alertada = True
        session.add(n)
    session.commit()

    usuarios = _mapa_usuarios(session)
    comentarios = session.exec(select(TareaComentario).where(TareaComentario.tarea_id == tarea_id)
                               .order_by(TareaComentario.creado_en)).all()
    item = _serializar(tarea, asignados, usuarios, session, user, len(comentarios))
    item["lista_comentarios"] = [{
        "id": c.id, "texto": c.texto, "creado_en": c.creado_en.isoformat(timespec="minutes"),
        "usuario": usuarios.get(c.usuario_id), "mio": c.usuario_id == user.id,
    } for c in comentarios]
    return item


class TareaEdit(BaseModel):
    titulo: Optional[str] = None
    descripcion: Optional[str] = None
    prioridad: Optional[str] = None
    fecha_limite: Optional[str] = None
    recordatorio_min: Optional[int] = None
    paciente_id: Optional[int] = None
    agregar_asignados: List[int] = []


@router.put("/api/tareas/{tarea_id}")
def editar_tarea(tarea_id: int, data: TareaEdit, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    tarea, asignados = _cargar(session, tarea_id, user)
    if tarea.creador_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo quien creó la tarea puede editarla")
    if tarea.cancelada:
        raise HTTPException(status_code=400, detail="La tarea está cancelada")

    if data.titulo is not None:
        if not data.titulo.strip():
            raise HTTPException(status_code=400, detail="El título es obligatorio")
        tarea.titulo = data.titulo.strip()[:200]
    if data.descripcion is not None:
        tarea.descripcion = data.descripcion.strip() or None
    if data.prioridad is not None:
        if data.prioridad not in PRIORIDADES:
            raise HTTPException(status_code=400, detail="Prioridad inválida")
        tarea.prioridad = data.prioridad
    nueva_fecha = _parse_fecha(data.fecha_limite) if data.fecha_limite is not None else tarea.fecha_limite
    fecha_cambio = nueva_fecha != tarea.fecha_limite
    tarea.fecha_limite = nueva_fecha
    if data.recordatorio_min is not None:
        tarea.recordatorio_min = data.recordatorio_min if data.recordatorio_min > 0 else None
        fecha_cambio = True
    if data.paciente_id is not None:
        tarea.paciente_id = data.paciente_id or None
    tarea.actualizado_en = datetime.now()
    session.add(tarea)

    remitente = _nombre(user, session)
    for a in asignados:
        if fecha_cambio:
            a.recordatorio_notificado = False
            a.vencida_notificada = False
            session.add(a)
        if a.usuario_id != user.id and a.estado in ("PENDIENTE", "EN_PROCESO"):
            _notificar(session, a.usuario_id, "TAREA_ESTADO", f"{remitente} modificó una tarea", tarea.titulo,
                       tarea_id=tarea.id, de_usuario_id=user.id)
    ya = {a.usuario_id for a in asignados}
    for uid in set(data.agregar_asignados) - ya:
        nuevo = session.get(User, uid)
        if not nuevo or not getattr(nuevo, "activo", True):
            continue
        session.add(TareaAsignado(tarea_id=tarea.id, usuario_id=uid))
        if uid != user.id:
            _notificar(session, uid, "TAREA_NUEVA", f"Nueva tarea de {remitente}", tarea.titulo,
                       tarea_id=tarea.id, de_usuario_id=user.id)
    session.commit()
    return {"ok": True}


@router.post("/api/tareas/{tarea_id}/cancelar")
def cancelar_tarea(tarea_id: int, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    tarea, asignados = _cargar(session, tarea_id, user)
    if tarea.creador_id != user.id and user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo quien creó la tarea puede cancelarla")
    tarea.cancelada = True
    tarea.actualizado_en = datetime.now()
    session.add(tarea)
    remitente = _nombre(user, session)
    for a in asignados:
        if a.usuario_id != user.id:
            _notificar(session, a.usuario_id, "TAREA_ESTADO", f"{remitente} canceló una tarea", tarea.titulo,
                       tarea_id=tarea.id, de_usuario_id=user.id)
    session.commit()
    return {"ok": True}


class EstadoIn(BaseModel):
    estado: str
    motivo: Optional[str] = None


@router.post("/api/tareas/{tarea_id}/estado")
def cambiar_estado(tarea_id: int, data: EstadoIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    tarea, asignados = _cargar(session, tarea_id, user)
    if tarea.cancelada:
        raise HTTPException(status_code=400, detail="La tarea fue cancelada")
    mio = next((a for a in asignados if a.usuario_id == user.id), None)
    if not mio:
        raise HTTPException(status_code=403, detail="Esta tarea no está asignada a ti")
    if data.estado not in ESTADOS_ASIGNADO:
        raise HTTPException(status_code=400, detail="Estado inválido")
    motivo = (data.motivo or "").strip()
    if data.estado == "RECHAZADA" and not motivo:
        raise HTTPException(status_code=400, detail="Indica el motivo del rechazo")
    if mio.estado == data.estado:
        return {"ok": True}

    mio.estado = data.estado
    mio.motivo = motivo[:500] or None
    mio.actualizado_en = datetime.now()
    if not mio.visto_en:
        mio.visto_en = mio.actualizado_en
    session.add(mio)
    tarea.actualizado_en = mio.actualizado_en
    session.add(tarea)
    if tarea.creador_id != user.id:
        texto = tarea.titulo + (f" — Motivo: {motivo}" if motivo else "")
        _notificar(session, tarea.creador_id, "TAREA_ESTADO",
                   f"{_nombre(user, session)}: {ESTADO_LABEL[data.estado]}", texto,
                   tarea_id=tarea.id, de_usuario_id=user.id)
    session.commit()
    return {"ok": True}


class ComentarioIn(BaseModel):
    texto: str


@router.post("/api/tareas/{tarea_id}/comentarios")
def comentar(tarea_id: int, data: ComentarioIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    tarea, asignados = _cargar(session, tarea_id, user)
    texto = (data.texto or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Escribe un comentario")
    session.add(TareaComentario(tarea_id=tarea.id, usuario_id=user.id, texto=texto[:4000]))
    tarea.actualizado_en = datetime.now()
    session.add(tarea)
    destinatarios = {tarea.creador_id} | {a.usuario_id for a in asignados}
    destinatarios.discard(user.id)
    remitente = _nombre(user, session)
    for uid in destinatarios:
        _notificar(session, uid, "TAREA_COMENTARIO", f"{remitente} comentó en: {tarea.titulo}", texto[:300],
                   tarea_id=tarea.id, de_usuario_id=user.id)
    session.commit()
    return {"ok": True}


# ------------------------------------------------------------------ mensajes
class MensajeIn(BaseModel):
    para_id: int
    texto: str


@router.post("/api/mensajes")
def enviar_mensaje(data: MensajeIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    texto = (data.texto or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Escribe un mensaje")
    if data.para_id == user.id:
        raise HTTPException(status_code=400, detail="No puedes enviarte un mensaje a ti mismo")
    destino = session.get(User, data.para_id)
    if not destino:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")
    if not getattr(destino, "activo", True):
        raise HTTPException(status_code=400, detail="Ese usuario está deshabilitado")
    m = MensajeInterno(de_id=user.id, para_id=data.para_id, texto=texto[:4000])
    session.add(m)
    _notificar(session, data.para_id, "MENSAJE", f"Mensaje de {_nombre(user, session)}", texto[:300],
               de_usuario_id=user.id)
    session.commit()
    return {"id": m.id}


class MensajeTodosIn(BaseModel):
    texto: str


@router.post("/api/mensajes/todos")
def enviar_mensaje_a_todos(data: MensajeTodosIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    """Envía el mismo mensaje a todo el equipo (menos a quien lo envía). Cada persona lo recibe
    en su conversación con el remitente, con aviso en la campana."""
    texto = (data.texto or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Escribe un mensaje")
    destinatarios = session.exec(select(User.id).where(User.id != user.id, User.activo == True)).all()  # noqa: E712
    remitente = _nombre(user, session)
    for uid in destinatarios:
        session.add(MensajeInterno(de_id=user.id, para_id=uid, texto=texto[:4000]))
        _notificar(session, uid, "MENSAJE", f"Mensaje para todos de {remitente}", texto[:300], de_usuario_id=user.id)
    session.commit()
    return {"enviados": len(destinatarios)}


@router.get("/api/mensajes/conversaciones")
def conversaciones(session: Session = Depends(get_session), user: User = Depends(_usuario)):
    msgs = session.exec(select(MensajeInterno).where(
        or_(MensajeInterno.de_id == user.id, MensajeInterno.para_id == user.id)
    ).order_by(MensajeInterno.creado_en.desc()).limit(2000)).all()
    usuarios = _mapa_usuarios(session)
    convs = {}
    for m in msgs:
        otro = m.para_id if m.de_id == user.id else m.de_id
        c = convs.get(otro)
        if not c:
            c = convs[otro] = {"usuario": usuarios.get(otro), "ultimo": m.texto[:120],
                               "fecha": m.creado_en.isoformat(timespec="minutes"), "mio": m.de_id == user.id,
                               "no_leidos": 0}
        if m.para_id == user.id and not m.leido_en:
            c["no_leidos"] += 1
    return list(convs.values())


@router.get("/api/mensajes/{otro_id}")
def chat(otro_id: int, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    msgs = session.exec(select(MensajeInterno).where(
        or_((MensajeInterno.de_id == user.id) & (MensajeInterno.para_id == otro_id),
            (MensajeInterno.de_id == otro_id) & (MensajeInterno.para_id == user.id))
    ).order_by(MensajeInterno.creado_en.desc()).limit(300)).all()
    ahora = datetime.now()
    for m in msgs:
        if m.para_id == user.id and not m.leido_en:
            m.leido_en = ahora
            session.add(m)
    for n in session.exec(select(Notificacion).where(Notificacion.usuario_id == user.id,
                                                     Notificacion.tipo == "MENSAJE",
                                                     Notificacion.de_usuario_id == otro_id,
                                                     Notificacion.leida_en == None)).all():  # noqa: E711
        n.leida_en = ahora
        n.alertada = True
        session.add(n)
    session.commit()
    return [{"id": m.id, "texto": m.texto, "mio": m.de_id == user.id,
             "fecha": m.creado_en.isoformat(timespec="minutes"),
             "leido_en": m.leido_en.isoformat(timespec="minutes") if m.leido_en else None}
            for m in reversed(msgs)]


# ------------------------------------------------------------------ avisos (campana)
def _generar_recordatorios(session: Session, user: User):
    """Crea avisos de recordatorio y de vencimiento pendientes para este usuario."""
    ahora = datetime.now()
    filas = session.exec(
        select(TareaAsignado, Tarea).join(Tarea, Tarea.id == TareaAsignado.tarea_id).where(
            TareaAsignado.usuario_id == user.id,
            TareaAsignado.estado.in_(("PENDIENTE", "EN_PROCESO")),
            Tarea.cancelada == False,  # noqa: E712
            Tarea.fecha_limite != None,  # noqa: E711
        )
    ).all()
    cambios = False
    for a, t in filas:
        if not a.vencida_notificada and t.fecha_limite <= ahora:
            _notificar(session, user.id, "TAREA_VENCIDA", "Tarea vencida", f"{t.titulo} · venció {_fmt_fecha(t.fecha_limite)}",
                       tarea_id=t.id)
            a.vencida_notificada = True
            a.recordatorio_notificado = True
            session.add(a)
            cambios = True
        elif (not a.recordatorio_notificado and t.recordatorio_min
              and t.fecha_limite - timedelta(minutes=t.recordatorio_min) <= ahora < t.fecha_limite):
            _notificar(session, user.id, "TAREA_RECORDATORIO", "Recordatorio de tarea",
                       f"{t.titulo} · vence {_fmt_fecha(t.fecha_limite)}", tarea_id=t.id)
            a.recordatorio_notificado = True
            session.add(a)
            cambios = True
    if cambios:
        session.commit()


@router.get("/api/avisos")
def avisos(session: Session = Depends(get_session), user: User = Depends(_usuario)):
    _generar_recordatorios(session, user)

    base = select(Notificacion).where(Notificacion.usuario_id == user.id)
    no_leidas = session.exec(select(func.count()).select_from(
        base.where(Notificacion.leida_en == None).subquery())).one()  # noqa: E711
    recientes = session.exec(base.order_by(Notificacion.creado_en.desc()).limit(20)).all()
    nuevas = session.exec(base.where(Notificacion.alertada == False)  # noqa: E712
                          .order_by(Notificacion.creado_en).limit(10)).all()

    pendientes = session.exec(select(func.count()).select_from(
        select(TareaAsignado.id).join(Tarea, Tarea.id == TareaAsignado.tarea_id).where(
            TareaAsignado.usuario_id == user.id,
            TareaAsignado.estado.in_(("PENDIENTE", "EN_PROCESO")),
            Tarea.cancelada == False,  # noqa: E712
        ).subquery())).one()
    mensajes = session.exec(select(func.count()).select_from(
        select(MensajeInterno.id).where(MensajeInterno.para_id == user.id,
                                        MensajeInterno.leido_en == None).subquery())).one()  # noqa: E711

    def ser(n):
        return {"id": n.id, "tipo": n.tipo, "titulo": n.titulo, "texto": n.texto, "tarea_id": n.tarea_id,
                "de_usuario_id": n.de_usuario_id, "creado_en": n.creado_en.isoformat(timespec="minutes"),
                "leida": n.leida_en is not None}

    resultado = {"no_leidas": no_leidas, "tareas_pendientes": pendientes, "mensajes_no_leidos": mensajes,
                 "items": [ser(n) for n in recientes], "nuevas": [ser(n) for n in nuevas]}
    if nuevas:
        for n in nuevas:
            n.alertada = True
            session.add(n)
        session.commit()
    return resultado


class LeerIn(BaseModel):
    ids: List[int] = []
    todas: bool = False


@router.post("/api/avisos/leer")
def marcar_leidas(data: LeerIn, session: Session = Depends(get_session), user: User = Depends(_usuario)):
    q = select(Notificacion).where(Notificacion.usuario_id == user.id, Notificacion.leida_en == None)  # noqa: E711
    if not data.todas:
        if not data.ids:
            return {"ok": True}
        q = q.where(Notificacion.id.in_(data.ids))
    ahora = datetime.now()
    for n in session.exec(q).all():
        n.leida_en = ahora
        n.alertada = True
        session.add(n)
    session.commit()
    return {"ok": True}
