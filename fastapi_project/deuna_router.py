"""
Transferencias Deuna recibidas por cada clínica.

MacroDroid (un celular Android por clínica) reenvía cada notificación de Deuna
"... te pagó $X ..." a POST /api/webhooks/deuna. Cada clínica tiene su propia
clave secreta, y la clave que llega identifica a qué clínica pertenece el pago:

    DEUNA_WEBHOOK_SECRET_1  -> LA MAGDALENA (sucursal_id 1)
    DEUNA_WEBHOOK_SECRET_9  -> EL CONDADO   (sucursal_id 9)

El panel /static/transferencias.html (solo admin) lista las transferencias y
permite conciliarlas con los pagos (forma_pago TR) o abonos por transferencia
registrados en recepción.

Payphone (pagos con tarjeta, solo LA MAGDALENA): el celular reenvía la notificación
"You have received a payment of NOMBRE for an amount of $ 37.45." a POST /api/webhooks/payphone
con la clave PAYPHONE_WEBHOOK_SECRET_<sucursal>. Se guarda en la misma tabla con origen=PAYPHONE
y se concilia contra pagos TC / abonos TARJETA. Payphone cobra al paciente un 7% de recargo:
el monto que se busca en recepción es el recibido / 1.07 ($37.45 -> $35.00).

Prueba manual:
    curl -X POST https://<dominio>/api/webhooks/deuna \
      -H "Content-Type: application/json" \
      -H "X-Webhook-Secret: <clave de la clínica>" \
      -d '{"app":"Deuna","titulo":"🤑 Recibiste $20,00","texto":"Juan Perez Lopez te pagó $20,00 desde la cta. ******5501 el 04 dic 2026"}'
    -> {"ok":true}   (repetido antes de 2 minutos -> {"ok":true,"duplicado":true})
"""
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, SQLModel, select
from starlette.concurrency import run_in_threadpool

from database import get_session, engine
from models import PagoDeuna, DeunaHeartbeat, ConciliacionDeuna, Pago, Atencion, AtencionDetalle, Paciente, HistorialAbono, User

logger = logging.getLogger("deuna")

router = APIRouter(tags=["deuna"])

DEDUPE_VENTANA = timedelta(minutes=2)
HEARTBEAT_ALERTA_MIN = 30
RATE_LIMIT_POR_MINUTO = 60
METODOS_TRANSFERENCIA = ("TR", "TRANSFERENCIA")
METODOS_TARJETA = ("TC", "TARJETA", "TARJETA DE CREDITO", "TARJETA DE CRÉDITO")
RECARGO_PAYPHONE = Decimal("1.07")   # 7% que se cobra al paciente por pagar con tarjeta


def origen_de(p) -> str:
    return (getattr(p, "origen", None) or "DEUNA").upper()


def metodos_de(origen: str):
    return METODOS_TARJETA if (origen or "").upper() == "PAYPHONE" else METODOS_TRANSFERENCIA


def monto_a_conciliar(origen: str, monto: Optional[Decimal]) -> Optional[Decimal]:
    """Monto que debe estar registrado en recepción: en Payphone, sin el 7% de recargo."""
    if monto is None:
        return None
    if (origen or "").upper() == "PAYPHONE":
        return (Decimal(monto) / RECARGO_PAYPHONE).quantize(Decimal("0.01"))
    return Decimal(monto)


def montos_validos(origen: str, monto: Optional[Decimal]) -> List[Decimal]:
    """Montos aceptados como coincidencia exacta (Payphone: sin recargo o, por si acaso, el total)."""
    if monto is None:
        return []
    base = monto_a_conciliar(origen, monto)
    return [base] if base == monto else [base, Decimal(monto)]
ESTADOS = ("nuevo", "sin_parsear", "conciliado", "duplicado")

# ---------------------------------------------------------------------------
# Parseo
# ---------------------------------------------------------------------------
TEXTO_RE = re.compile(
    r"^(.+?) te pag[óo] \$([\d.,]+) desde la cta\. \*+(\d{4}) el (\d{1,2} \w{3} \d{4})",
    re.IGNORECASE,
)
TITULO_RE = re.compile(r"Recibiste \$([\d.,]+)", re.IGNORECASE)

MESES = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "set": 9, "oct": 10, "nov": 11, "dic": 12,
}


_DECIMAL_FINAL_RE = re.compile(r"[.,](\d{2})$")


def parse_monto(valor: Optional[str]) -> Optional[Decimal]:
    """
    Deuna usa coma decimal ("$1,00"), pero se aceptan ambos formatos:
    si termina en separador + exactamente 2 dígitos, ese es el decimal y el resto
    de separadores son de miles; si no, es un monto entero.
      '1,00' -> 1.00   '20,50' -> 20.50   '1.250,00' -> 1250.00
      '1,250.00' -> 1250.00   '1.250' -> 1250.00   '20' -> 20.00
    """
    if not valor:
        return None
    s = valor.strip()
    try:
        m = _DECIMAL_FINAL_RE.search(s)
        if m:
            entero = re.sub(r"[.,]", "", s[:m.start()]) or "0"
            numero = f"{entero}.{m.group(1)}"
        else:
            numero = re.sub(r"[.,]", "", s)
        if not numero.replace(".", "").isdigit():
            return None
        return Decimal(numero).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def parse_fecha(valor: Optional[str]) -> Optional[date]:
    """'04 dic 2026' -> date(2026, 12, 4)"""
    if not valor:
        return None
    try:
        dia, mes, anio = valor.strip().split()
        return date(int(anio), MESES[mes.lower()[:3]], int(dia))
    except (ValueError, KeyError):
        return None


def parse_notificacion(titulo: Optional[str], texto: Optional[str]) -> dict:
    """Devuelve los campos extraídos y el estado ('nuevo' o 'sin_parsear')."""
    datos = {"pagador_nombre": None, "monto": None, "cuenta_ultimos4": None,
             "fecha_pago": None, "estado": "sin_parsear"}
    m = TEXTO_RE.match((texto or "").strip())
    if m:
        datos["pagador_nombre"] = m.group(1).strip()[:255]
        datos["monto"] = parse_monto(m.group(2))
        datos["cuenta_ultimos4"] = m.group(3)
        datos["fecha_pago"] = parse_fecha(m.group(4))
        if datos["monto"] is not None:
            datos["estado"] = "nuevo"
    if datos["monto"] is None and titulo:
        mt = TITULO_RE.search(titulo)
        if mt:
            datos["monto"] = parse_monto(mt.group(1))
    return datos


PAYPHONE_RE = re.compile(
    r"(?:received a payment of|recibido un pago de)\s+(.+?)\s+"
    r"(?:for an amount of|por (?:un |el )?(?:monto|valor|importe) de)\s*(?:USD|US)?\s*\$?\s*([\d.,]+)",
    re.IGNORECASE)


def es_aviso_de_pago_payphone(titulo: Optional[str], texto: Optional[str]) -> bool:
    """Payphone también manda publicidad (eventos, promociones): solo interesan los pagos recibidos."""
    t = f"{titulo or ''} {texto or ''}"
    return bool(re.search(r"receiv|recib", t, re.IGNORECASE))


def parse_payphone(titulo: Optional[str], texto: Optional[str]) -> dict:
    """'You have received a payment of ANGIE ZAMBRANO for an amount of $ 37.45.'"""
    datos = {"pagador_nombre": None, "monto": None, "cuenta_ultimos4": None,
             "fecha_pago": None, "estado": "sin_parsear"}
    m = PAYPHONE_RE.search((texto or "").strip())
    if m:
        datos["pagador_nombre"] = m.group(1).strip()[:255]
        datos["monto"] = parse_monto(m.group(2).rstrip(".,"))
        if datos["monto"] is not None:
            datos["estado"] = "nuevo"
    return datos


def _campo_lenient(raw: str, nombres: List[str], hasta_fin: bool) -> Optional[str]:
    """Extrae un campo de un JSON mal formado (p. ej. comillas sin escapar en el texto)."""
    alternativas = "|".join(nombres)
    if hasta_fin:
        patron = rf'"(?:{alternativas})"\s*:\s*"(.*)"\s*\}}\s*$'
    else:
        patron = rf'"(?:{alternativas})"\s*:\s*"(.*?)"\s*,\s*"'
    m = re.search(patron, raw, re.DOTALL)
    return m.group(1) if m else None


def extraer_body(raw: str) -> dict:
    """Lee app/título/texto del cuerpo. Nunca lanza excepción."""
    data = None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        def _s(v):
            return None if v is None else str(v)
        return {
            "app": _s(data.get("app")),
            "titulo": _s(data.get("titulo", data.get("título"))),
            "texto": _s(data.get("texto")),
            "bateria": _s(data.get("bateria", data.get("batería"))),
        }
    # JSON inválido: intento rescatar los campos
    return {
        "app": None,
        "titulo": _campo_lenient(raw, ["titulo", "título"], hasta_fin=False),
        "texto": _campo_lenient(raw, ["texto"], hasta_fin=True),
        "bateria": None,
    }


# ---------------------------------------------------------------------------
# Seguridad del webhook
# ---------------------------------------------------------------------------
_SECRET_PREFIX = "DEUNA_WEBHOOK_SECRET_"
_PAYPHONE_PREFIX = "PAYPHONE_WEBHOOK_SECRET_"


def _secretos_por_sucursal(prefijo: str = _SECRET_PREFIX) -> dict:
    out = {}
    for k, v in os.environ.items():
        if k.startswith(prefijo) and v:
            try:
                out[int(k[len(prefijo):])] = v
            except ValueError:
                pass
    return out


def sucursal_por_secreto(recibido: Optional[str], prefijo: str = _SECRET_PREFIX) -> Optional[int]:
    """Compara contra todas las claves en tiempo constante; devuelve la sucursal o None."""
    recibido_b = (recibido or "").encode("utf-8")
    encontrada = None
    for suc_id, secreto in _secretos_por_sucursal(prefijo).items():
        if hmac.compare_digest(recibido_b, secreto.encode("utf-8")) and recibido_b:
            encontrada = suc_id
    return encontrada


def _es_https(request: Request) -> bool:
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        return True
    host = (request.url.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "testserver")  # desarrollo local y tests


_rate_lock = threading.Lock()
_rate_hits = defaultdict(deque)


def _rate_limit_ok(request: Request) -> bool:
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() \
        or (request.client.host if request.client else "?")
    ahora = time.monotonic()
    with _rate_lock:
        q = _rate_hits[ip]
        while q and ahora - q[0] > 60:
            q.popleft()
        if len(q) >= RATE_LIMIT_POR_MINUTO:
            return False
        q.append(ahora)
        return True


def reset_rate_limit():
    with _rate_lock:
        _rate_hits.clear()


async def _validar_webhook(request: Request, prefijo: str = _SECRET_PREFIX) -> int:
    if not _es_https(request):
        raise HTTPException(status_code=403, detail="Solo HTTPS")
    if not _rate_limit_ok(request):
        raise HTTPException(status_code=429, detail="Demasiadas peticiones")
    recibido = request.headers.get("x-webhook-secret")
    sucursal_id = sucursal_por_secreto(recibido, prefijo)
    if sucursal_id is None:
        # Diagnóstico sin exponer la clave: solo si vino el header, su largo y qué clínicas están configuradas
        logger.warning(
            prefijo.split("_")[0].title() + " webhook rechazado: clave inválida (ip=%s, header=%s, largo=%s, claves_configuradas=%s, ua=%s)",
            request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?"),
            "sí" if recibido else "NO", len(recibido or ""),
            sorted(_secretos_por_sucursal(prefijo).keys()) or "NINGUNA",
            (request.headers.get("user-agent") or "")[:40])
        raise HTTPException(status_code=401, detail="No autorizado")
    return sucursal_id


# ---------------------------------------------------------------------------
# Lógica de negocio post-guardado
# ---------------------------------------------------------------------------
@router.on_event("startup")
def _preparar_conciliaciones():
    """Crea la tabla de vínculos y copia los vínculos antiguos (1 pago por transferencia)."""
    try:
        SQLModel.metadata.create_all(engine, tables=[PagoDeuna.__table__, DeunaHeartbeat.__table__,
                                                     ConciliacionDeuna.__table__])
        with Session(engine) as s:
            ya = {r for r in s.exec(select(ConciliacionDeuna.deuna_id)).all()}
            legacy = s.exec(select(PagoDeuna).where(
                (PagoDeuna.pago_id.is_not(None)) | (PagoDeuna.historial_abono_id.is_not(None)))).all()
            n = 0
            for p in legacy:
                if p.id in ya:
                    continue
                if p.pago_id:
                    obj = s.get(Pago, p.pago_id)
                    tipo, ref = "PAGO", p.pago_id
                else:
                    obj = s.get(HistorialAbono, p.historial_abono_id)
                    tipo, ref = "ABONO", p.historial_abono_id
                if obj is None:
                    continue
                s.add(ConciliacionDeuna(deuna_id=p.id, tipo=tipo, ref_id=ref, monto=obj.monto,
                                        creado_por=p.conciliado_por, creado_en=p.conciliado_en or datetime.now()))
                n += 1
            if n:
                s.commit()
                logger.info("Conciliaciones Deuna migradas a tabla de vínculos: %s", n)
    except Exception:
        logger.exception("No se pudo preparar conciliaciones_deuna")


def _ids_ya_conciliados(session: Session, excluir_deuna_id: Optional[int] = None):
    q = select(ConciliacionDeuna.tipo, ConciliacionDeuna.ref_id)
    if excluir_deuna_id:
        q = q.where(ConciliacionDeuna.deuna_id != excluir_deuna_id)
    pagos, abonos = set(), set()
    for tipo, ref in session.exec(q).all():
        (pagos if tipo == "PAGO" else abonos).add(ref)
    return pagos, abonos


def _tokens_nombre(nombre: Optional[str]) -> List[str]:
    import unicodedata
    t = unicodedata.normalize("NFKD", (nombre or "").upper())
    t = "".join(ch for ch in t if not unicodedata.combining(ch))
    return [w for w in re.split(r"[^A-Z]+", t) if len(w) >= 3]


def similitud_nombre(pagador: Optional[str], paciente: Optional[str]) -> float:
    """Fracción de palabras del pagador que aparecen (aprox.) en el nombre del paciente.
    Tolera errores de una letra: Daysi~Deysi, Coba~Cobo."""
    from difflib import SequenceMatcher
    a, b = _tokens_nombre(pagador), _tokens_nombre(paciente)
    if not a or not b:
        return 0.0
    hits = sum(1 for x in a if any(SequenceMatcher(None, x, y).ratio() >= 0.75 for y in b))
    return hits / len(a)


def buscar_candidatos(session: Session, sucursal_id: int, monto: Optional[Decimal],
                      fecha_ref: date, dias: int = 1, solo_mismo_monto: bool = True,
                      hasta_monto: bool = False,
                      excluir_deuna_id: Optional[int] = None,
                      hora_ref: Optional[datetime] = None,
                      pagador: Optional[str] = None,
                      origen: str = "DEUNA") -> List[dict]:
    """Pagos y abonos de la clínica cercanos a la fecha, aún sin conciliar: por transferencia (TR)
    para Deuna, con tarjeta (TC) para Payphone. 'monto' es lo recibido; en Payphone se busca sin el 7%."""
    metodos = metodos_de(origen)
    validos = montos_validos(origen, monto)
    desde = datetime.combine(fecha_ref - timedelta(days=dias), datetime.min.time())
    hasta = datetime.combine(fecha_ref + timedelta(days=dias + 1), datetime.min.time())
    pagos_usados, abonos_usados = _ids_ya_conciliados(session, excluir_deuna_id)

    q_pagos = (select(Pago, Atencion, Paciente)
               .join(Atencion, Pago.atencion_id == Atencion.id)
               .join(Paciente, Atencion.paciente_id == Paciente.id)
               .where(Atencion.sucursal_id == sucursal_id)
               .where(func.upper(func.trim(Pago.forma_pago)).in_(metodos))
               .where(Pago.fecha >= desde).where(Pago.fecha < hasta))
    q_abonos = (select(HistorialAbono, Paciente)
                .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
                .where(Paciente.sucursal_id == sucursal_id)
                .where(func.upper(func.trim(HistorialAbono.metodo_pago)).in_(metodos))
                .where(HistorialAbono.fecha >= desde).where(HistorialAbono.fecha < hasta))
    if hasta_monto and monto is not None:      # sirve para armar combinaciones ($40 = 20 + 20)
        q_pagos = q_pagos.where(Pago.monto <= monto)
        q_abonos = q_abonos.where(HistorialAbono.monto <= monto)
    elif solo_mismo_monto and monto is not None:
        q_pagos = q_pagos.where(Pago.monto.in_(validos))
        q_abonos = q_abonos.where(HistorialAbono.monto.in_(validos))

    def _nombre(p: Paciente):
        return f"{p.nombres or ''} {p.apellidos or ''}".strip()

    out = []
    for pago, at, pac in session.exec(q_pagos).all():
        if pago.id in pagos_usados:
            continue
        out.append({"tipo": "PAGO", "id": pago.id, "fecha": pago.fecha.isoformat(),
                    "monto": float(pago.monto), "paciente": _nombre(pac),
                    "detalle": f"Atención #{at.id}" + (f" · Ref {pago.referencia}" if pago.referencia else ""),
                    "atencion_id": at.id})
    for ha, pac in session.exec(q_abonos).all():
        if ha.id in abonos_usados:
            continue
        out.append({"tipo": "ABONO", "id": ha.id, "fecha": ha.fecha.isoformat(),
                    "monto": float(ha.monto), "paciente": _nombre(pac),
                    "detalle": ha.concepto or "Abono", "atencion_id": ha.atencion_id})

    # Ordena por cercanía a la hora en que llegó la transferencia (o al mediodía de la fecha del banco)
    ref_dt = hora_ref if hora_ref and hora_ref.date() == fecha_ref else         datetime.combine(fecha_ref, datetime.min.time()) + timedelta(hours=12)
    for c in out:
        c["dias_diferencia"] = (datetime.fromisoformat(c["fecha"]).date() - fecha_ref).days
        c["similitud_nombre"] = round(similitud_nombre(pagador, c["paciente"]), 2)
        c["coincide_nombre"] = c["similitud_nombre"] >= 0.5
    validos_f = [float(v) for v in validos]
    out.sort(key=lambda c: (0 if any(abs(c["monto"] - v) < 0.005 for v in validos_f) else 1,
                            0 if c["coincide_nombre"] else 1,
                            -c["similitud_nombre"],
                            abs((datetime.fromisoformat(c["fecha"]) - ref_dt).total_seconds())))
    return out


def sugerir_conciliacion(session: Session, p: PagoDeuna) -> List[dict]:
    """Un pago del mismo monto; si no hay, la mejor combinación de 2-3 pagos del mismo día
    que sume exactamente el monto (prefiere nombres que coinciden y horas cercanas)."""
    if p.monto is None or p.sucursal_id is None:
        return []
    fecha_ref = p.fecha_pago or p.recibido_en.date()
    kw = dict(excluir_deuna_id=p.id, hora_ref=p.recibido_en, pagador=p.pagador_nombre, origen=origen_de(p))
    exactos = buscar_candidatos(session, p.sucursal_id, p.monto, fecha_ref, dias=1, **kw)
    if exactos:
        return [exactos[0]]
    from itertools import combinations
    menores = [c for c in buscar_candidatos(session, p.sucursal_id, p.monto, fecha_ref, dias=0,
                                            hasta_monto=True, **kw)
               if c["monto"] < float(p.monto) - 0.005][:12]
    objetivo = int(round(float(monto_a_conciliar(origen_de(p), p.monto)) * 100))
    ref_dt = p.recibido_en
    mejor, mejor_key = None, None
    for r in (2, 3):
        for combo in combinations(menores, r):
            if sum(int(round(c["monto"] * 100)) for c in combo) != objetivo:
                continue
            key = (-sum(c["similitud_nombre"] for c in combo),
                   sum(abs((datetime.fromisoformat(c["fecha"]) - ref_dt).total_seconds()) for c in combo))
            if mejor_key is None or key < mejor_key:
                mejor, mejor_key = list(combo), key
        if mejor:
            break
    return mejor or []


def buscar_deudores(session: Session, sucursal_id: int, monto: Optional[Decimal],
                    pagador: Optional[str]) -> List[dict]:
    """Atenciones de la clínica con saldo pendiente (total de detalles - pagos > 0.01),
    con el mismo criterio que recepción. Sirve cuando la transferencia es el pago de una deuda
    y recepción todavía no registró el pago."""
    tot = (select(AtencionDetalle.atencion_id,
                  func.sum(AtencionDetalle.precio_unitario * AtencionDetalle.cantidad).label("total"))
           .group_by(AtencionDetalle.atencion_id).subquery())
    pag = (select(Pago.atencion_id, func.sum(Pago.monto).label("pagado"))
           .group_by(Pago.atencion_id).subquery())
    q = (select(Atencion.id, Atencion.fecha, Paciente.id, Paciente.nombres, Paciente.apellidos,
                tot.c.total, func.coalesce(pag.c.pagado, 0))
         .join(tot, tot.c.atencion_id == Atencion.id)
         .outerjoin(pag, pag.c.atencion_id == Atencion.id)
         .join(Paciente, Atencion.paciente_id == Paciente.id)
         .where(Atencion.sucursal_id == sucursal_id)
         .where(tot.c.total - func.coalesce(pag.c.pagado, 0) > 0.01))
    monto_f = float(monto) if monto is not None else None
    out = []
    for at_id, at_fecha, pac_id, nom, ape, total, pagado in session.exec(q).all():
        saldo = round(float(total) - float(pagado), 2)
        paciente = f"{nom or ''} {ape or ''}".strip()
        sim = round(similitud_nombre(pagador, paciente), 2)
        out.append({"atencion_id": at_id, "fecha": at_fecha.isoformat(), "paciente_id": pac_id,
                    "paciente": paciente, "total": round(float(total), 2), "pagado": round(float(pagado), 2),
                    "saldo": saldo, "similitud_nombre": sim, "coincide_nombre": sim >= 0.5,
                    "saldo_igual": monto_f is not None and abs(saldo - monto_f) < 0.005,
                    "cubre": monto_f is not None and saldo + 0.005 >= monto_f})
    out.sort(key=lambda d: (0 if d["coincide_nombre"] else 1, 0 if d["saldo_igual"] else 1,
                            -d["similitud_nombre"],
                            abs(d["saldo"] - monto_f) if monto_f is not None else 0,
                            d["fecha"]))
    return out


def procesar_pago_deuna(session: Session, pago: PagoDeuna) -> None:
    """
    Se ejecuta después de guardar cada transferencia. Hoy solo deja una sugerencia de
    conciliación (pago TR o abono del mismo monto, ±1 día) para mostrarla en el panel.
    Nunca concilia automáticamente. Si falla, la transferencia ya quedó guardada.
    """
    if pago.monto is None or pago.sucursal_id is None:
        return
    fecha_ref = pago.fecha_pago or pago.recibido_en.date()
    cands = buscar_candidatos(session, pago.sucursal_id, pago.monto, fecha_ref, dias=1,
                              excluir_deuna_id=pago.id, hora_ref=pago.recibido_en,
                              pagador=pago.pagador_nombre, origen=origen_de(pago))
    if cands:
        pago.sugerido_tipo = cands[0]["tipo"]
        pago.sugerido_id = cands[0]["id"]
        session.add(pago)
        session.commit()


# ---------------------------------------------------------------------------
# Webhooks (públicos, protegidos por clave)
# ---------------------------------------------------------------------------
def _guardar_notificacion(session: Session, sucursal_id: int, raw: str, origen: str = "DEUNA") -> dict:
    campos = extraer_body(raw)
    titulo, texto = campos["titulo"], campos["texto"]
    if origen == "PAYPHONE" and not es_aviso_de_pago_payphone(titulo, texto):
        logger.info("Payphone: notificación que no es un pago, ignorada (%s)", (titulo or "")[:60])
        return {"ok": True, "ignorado": True}
    base_hash = texto if texto is not None else raw
    hash_dedupe = hashlib.sha256(base_hash.encode("utf-8")).hexdigest()
    ahora = datetime.now()

    existente = session.exec(
        select(PagoDeuna.id)
        .where(PagoDeuna.sucursal_id == sucursal_id)
        .where(PagoDeuna.hash_dedupe == hash_dedupe)
        .where(PagoDeuna.origen == origen)
        .where(PagoDeuna.recibido_en >= ahora - DEDUPE_VENTANA)
    ).first()
    if existente:
        logger.info("Deuna duplicado ignorado (sucursal=%s, id existente=%s)", sucursal_id, existente)
        return {"ok": True, "duplicado": True}

    try:
        datos = parse_payphone(titulo, texto) if origen == "PAYPHONE" else parse_notificacion(titulo, texto)
    except Exception:  # nunca fallar por parseo
        logger.exception("Error parseando notificación Deuna")
        datos = {"pagador_nombre": None, "monto": None, "cuenta_ultimos4": None,
                 "fecha_pago": None, "estado": "sin_parsear"}

    pago = PagoDeuna(
        sucursal_id=sucursal_id, recibido_en=ahora, created_at=ahora, origen=origen,
        titulo_raw=titulo, texto_raw=texto, body_raw=raw,
        hash_dedupe=hash_dedupe, **datos,
    )
    session.add(pago)
    session.commit()
    session.refresh(pago)
    logger.info("%s guardado id=%s sucursal=%s estado=%s", origen, pago.id, sucursal_id, pago.estado)

    try:
        procesar_pago_deuna(session, pago)
    except Exception:
        session.rollback()
        logger.exception("procesar_pago_deuna falló para id=%s (el pago quedó guardado)", pago.id)

    return {"ok": True}


@router.post("/api/webhooks/deuna")
async def webhook_deuna(request: Request, session: Session = Depends(get_session)):
    sucursal_id = await _validar_webhook(request)
    raw = (await request.body()).decode("utf-8", errors="replace")
    resultado = await run_in_threadpool(_guardar_notificacion, session, sucursal_id, raw)
    return JSONResponse(resultado)


@router.post("/api/webhooks/payphone")
async def webhook_payphone(request: Request, session: Session = Depends(get_session)):
    sucursal_id = await _validar_webhook(request, _PAYPHONE_PREFIX)
    raw = (await request.body()).decode("utf-8", errors="replace")
    resultado = await run_in_threadpool(_guardar_notificacion, session, sucursal_id, raw, "PAYPHONE")
    return JSONResponse(resultado)


def _guardar_heartbeat(session: Session, sucursal_id: int, raw: str):
    bateria = extraer_body(raw).get("bateria")
    hb = session.get(DeunaHeartbeat, sucursal_id) or DeunaHeartbeat(sucursal_id=sucursal_id)
    hb.ultimo = datetime.now()
    hb.bateria = (bateria or "")[:10] or None
    session.add(hb)
    session.commit()


@router.post("/api/webhooks/deuna/heartbeat")
async def webhook_deuna_heartbeat(request: Request, session: Session = Depends(get_session)):
    sucursal_id = await _validar_webhook(request)
    raw = (await request.body()).decode("utf-8", errors="replace")
    await run_in_threadpool(_guardar_heartbeat, session, sucursal_id, raw)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Panel de administración (solo admin)
# ---------------------------------------------------------------------------
def _admin(request: Request, session: Session = Depends(get_session)) -> User:
    from inventario_router import _get_current_user_from_request
    user = _get_current_user_from_request(request, session)
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo administradores")
    return user


def _serializar(p: PagoDeuna, session: Session) -> dict:
    vinculos = []
    for v in session.exec(select(ConciliacionDeuna).where(ConciliacionDeuna.deuna_id == p.id)
                          .order_by(ConciliacionDeuna.id)).all():
        if v.tipo == "PAGO":
            row = session.exec(select(Pago, Atencion, Paciente)
                               .join(Atencion, Pago.atencion_id == Atencion.id)
                               .join(Paciente, Atencion.paciente_id == Paciente.id)
                               .where(Pago.id == v.ref_id)).first()
            if row:
                pg, at, pac = row
                vinculos.append({"tipo": "PAGO", "id": pg.id, "monto": float(pg.monto),
                                 "fecha": pg.fecha.isoformat(), "atencion_id": at.id,
                                 "paciente": f"{pac.nombres or ''} {pac.apellidos or ''}".strip()})
                continue
        else:
            row = session.exec(select(HistorialAbono, Paciente)
                               .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
                               .where(HistorialAbono.id == v.ref_id)).first()
            if row:
                ha, pac = row
                vinculos.append({"tipo": "ABONO", "id": ha.id, "monto": float(ha.monto),
                                 "fecha": ha.fecha.isoformat(), "atencion_id": ha.atencion_id,
                                 "paciente": f"{pac.nombres or ''} {pac.apellidos or ''}".strip()})
                continue
        # el pago/abono fue borrado en recepción
        vinculos.append({"tipo": v.tipo, "id": v.ref_id, "monto": float(v.monto), "fecha": None,
                         "atencion_id": None, "paciente": "(registro eliminado)", "eliminado": True})
    return {
        "id": p.id,
        "sucursal_id": p.sucursal_id,
        "recibido_en": p.recibido_en.isoformat() if p.recibido_en else None,
        "fecha_pago": p.fecha_pago.isoformat() if p.fecha_pago else None,
        "pagador_nombre": p.pagador_nombre,
        "monto": float(p.monto) if p.monto is not None else None,
        "origen": origen_de(p),
        "monto_conciliar": float(monto_a_conciliar(origen_de(p), p.monto)) if p.monto is not None else None,
        "cuenta_ultimos4": p.cuenta_ultimos4,
        "estado": p.estado,
        "titulo_raw": p.titulo_raw,
        "texto_raw": p.texto_raw,
        "nota": p.nota,
        "conciliado_en": p.conciliado_en.isoformat() if p.conciliado_en else None,
        "vinculos": vinculos,
        "total_vinculado": round(sum(v["monto"] for v in vinculos), 2),
    }


@router.get("/api/deuna/pagos")
def listar_pagos_deuna(
    request: Request,
    sucursal_id: int,
    desde: Optional[date] = None,
    hasta: Optional[date] = None,
    estado: Optional[str] = None,
    origen: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(_admin),
):
    hoy = date.today()
    desde = desde or hoy.replace(day=1)
    hasta = hasta or hoy
    q = (select(PagoDeuna)
         .where(PagoDeuna.sucursal_id == sucursal_id)
         .where(PagoDeuna.recibido_en >= datetime.combine(desde, datetime.min.time()))
         .where(PagoDeuna.recibido_en < datetime.combine(hasta + timedelta(days=1), datetime.min.time()))
         .order_by(PagoDeuna.recibido_en.desc()))
    registros = session.exec(q).all()
    if origen:
        registros = [p for p in registros if origen_de(p) == origen.upper()]

    resumen = {e: {"cantidad": 0, "monto": 0.0} for e in ESTADOS}
    for p in registros:
        r = resumen.setdefault(p.estado, {"cantidad": 0, "monto": 0.0})
        r["cantidad"] += 1
        r["monto"] += float(p.monto or 0)
    for r in resumen.values():
        r["monto"] = round(r["monto"], 2)

    if estado:
        registros = [p for p in registros if p.estado == estado]

    items = []
    for p in registros:
        it = _serializar(p, session)
        it["sugerencia"] = []
        it["deuda_sugerida"] = None
        if p.estado == "nuevo" and p.monto is not None:
            it["sugerencia"] = sugerir_conciliacion(session, p)
            if not it["sugerencia"]:
                # Sin pago registrado: ¿es alguien que debe dinero? (solo si el nombre coincide)
                deud = [d for d in buscar_deudores(session, sucursal_id, monto_a_conciliar(origen_de(p), p.monto),
                                                   p.pagador_nombre)
                        if d["coincide_nombre"]]
                it["deuda_sugerida"] = deud[0] if deud else None
        items.append(it)

    hb = session.get(DeunaHeartbeat, sucursal_id)
    heartbeat = None
    if hb:
        minutos = int((datetime.now() - hb.ultimo).total_seconds() // 60)
        heartbeat = {"ultimo": hb.ultimo.isoformat(), "bateria": hb.bateria,
                     "minutos": minutos, "alerta": minutos > HEARTBEAT_ALERTA_MIN}

    return {
        "items": items,
        "resumen": resumen,
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "heartbeat": heartbeat,
        "webhook_configurado": sucursal_id in _secretos_por_sucursal(),
        "payphone_configurado": sucursal_id in _secretos_por_sucursal(_PAYPHONE_PREFIX),
    }


@router.get("/api/deuna/pagos/{deuna_id}/candidatos")
def candidatos_pago_deuna(deuna_id: int, dias: int = 0, todos: bool = False, modo: Optional[str] = None,
                          session: Session = Depends(get_session), user: User = Depends(_admin)):
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    fecha_ref = p.fecha_pago or p.recibido_en.date()
    dias = max(0, min(dias, 31))
    modo = modo or ("todos" if todos else "hasta")   # exacto | hasta (montos <= transferencia) | todos
    return buscar_candidatos(session, p.sucursal_id, p.monto, fecha_ref, dias=dias,
                             solo_mismo_monto=(modo == "exacto"), hasta_monto=(modo == "hasta"),
                             excluir_deuna_id=p.id,
                             hora_ref=p.recibido_en, pagador=p.pagador_nombre, origen=origen_de(p))


@router.get("/api/deuna/pagos/{deuna_id}/deudores")
def deudores_pago_deuna(deuna_id: int, session: Session = Depends(get_session),
                        user: User = Depends(_admin)):
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    return buscar_deudores(session, p.sucursal_id, monto_a_conciliar(origen_de(p), p.monto), p.pagador_nombre)


class ItemConciliacion(BaseModel):
    tipo: str  # PAGO | ABONO
    id: int


class ConciliarSchema(BaseModel):
    items: Optional[List[ItemConciliacion]] = None   # varios pagos para una transferencia
    tipo: Optional[str] = None                       # compatibilidad: un solo pago
    id: Optional[int] = None
    nota: Optional[str] = None


@router.post("/api/deuna/pagos/{deuna_id}/conciliar")
def conciliar_pago_deuna(deuna_id: int, data: ConciliarSchema,
                         session: Session = Depends(get_session), user: User = Depends(_admin)):
    """Solo marca la transferencia y anota qué pago(s) del paciente cubre. No modifica pagos."""
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    if p.estado == "conciliado":
        raise HTTPException(status_code=400, detail="Ya está conciliado")

    items = list(data.items or [])
    if not items and data.tipo and data.id:
        items = [ItemConciliacion(tipo=data.tipo, id=data.id)]
    if not items:
        raise HTTPException(status_code=400, detail="Seleccione al menos un pago")
    claves = {(i.tipo.upper(), i.id) for i in items}
    if len(claves) != len(items):
        raise HTTPException(status_code=400, detail="Hay pagos repetidos en la selección")

    pagos_usados, abonos_usados = _ids_ya_conciliados(session, excluir_deuna_id=p.id)
    vinculos = []
    for it in items:
        tipo = it.tipo.upper()
        if tipo == "PAGO":
            row = session.exec(select(Pago, Atencion).join(Atencion, Pago.atencion_id == Atencion.id)
                               .where(Pago.id == it.id)).first()
            if not row or row[1].sucursal_id != p.sucursal_id:
                raise HTTPException(status_code=400, detail=f"El pago #{it.id} no existe o es de otra clínica")
            if it.id in pagos_usados:
                raise HTTPException(status_code=400, detail=f"El pago #{it.id} ya está conciliado con otra transferencia")
            monto = row[0].monto
        elif tipo == "ABONO":
            row = session.exec(select(HistorialAbono, Paciente)
                               .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
                               .where(HistorialAbono.id == it.id)).first()
            if not row or row[1].sucursal_id != p.sucursal_id:
                raise HTTPException(status_code=400, detail=f"El abono #{it.id} no existe o es de otra clínica")
            if it.id in abonos_usados:
                raise HTTPException(status_code=400, detail=f"El abono #{it.id} ya está conciliado con otra transferencia")
            monto = row[0].monto
        else:
            raise HTTPException(status_code=400, detail="tipo debe ser PAGO o ABONO")
        vinculos.append(ConciliacionDeuna(deuna_id=p.id, tipo=tipo, ref_id=it.id, monto=monto,
                                          creado_por=user.id))

    for v in session.exec(select(ConciliacionDeuna).where(ConciliacionDeuna.deuna_id == p.id)).all():
        session.delete(v)
    for v in vinculos:
        session.add(v)
    # columnas antiguas: se conservan solo como referencia del primer vínculo
    p.pago_id = next((v.ref_id for v in vinculos if v.tipo == "PAGO"), None)
    p.historial_abono_id = next((v.ref_id for v in vinculos if v.tipo == "ABONO"), None)
    p.estado = "conciliado"
    p.conciliado_por = user.id
    p.conciliado_en = datetime.now()
    if data.nota is not None:
        p.nota = data.nota[:255]
    session.add(p)
    session.commit()
    session.refresh(p)
    return _serializar(p, session)


@router.post("/api/deuna/pagos/{deuna_id}/desconciliar")
def desconciliar_pago_deuna(deuna_id: int, session: Session = Depends(get_session),
                            user: User = Depends(_admin)):
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    for v in session.exec(select(ConciliacionDeuna).where(ConciliacionDeuna.deuna_id == p.id)).all():
        session.delete(v)
    p.pago_id = None
    p.historial_abono_id = None
    p.conciliado_por = None
    p.conciliado_en = None
    p.estado = "nuevo" if p.monto is not None and p.pagador_nombre else "sin_parsear"
    session.add(p)
    session.commit()
    session.refresh(p)
    return _serializar(p, session)


class EstadoSchema(BaseModel):
    estado: str  # duplicado | nuevo
    nota: Optional[str] = None


@router.post("/api/deuna/pagos/{deuna_id}/estado")
def cambiar_estado_pago_deuna(deuna_id: int, data: EstadoSchema,
                              session: Session = Depends(get_session), user: User = Depends(_admin)):
    """Permite marcar a mano una transferencia como duplicada (o devolverla a pendiente)."""
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    if data.estado not in ("duplicado", "nuevo"):
        raise HTTPException(status_code=400, detail="Estado no permitido")
    if p.estado == "conciliado":
        raise HTTPException(status_code=400, detail="Primero quite la conciliación")
    if data.estado == "nuevo":
        p.estado = "nuevo" if p.monto is not None and p.pagador_nombre else "sin_parsear"
    else:
        p.estado = "duplicado"
    if data.nota is not None:
        p.nota = data.nota[:255]
    session.add(p)
    session.commit()
    session.refresh(p)
    return _serializar(p, session)


@router.delete("/api/deuna/pagos/{deuna_id}")
def borrar_pago_deuna(deuna_id: int, session: Session = Depends(get_session),
                      user: User = Depends(_admin)):
    """Borra solo la notificación recibida. No toca pagos, abonos, gastos ni saldos."""
    p = session.get(PagoDeuna, deuna_id)
    if not p:
        raise HTTPException(status_code=404, detail="No encontrado")
    if p.estado == "conciliado":
        raise HTTPException(status_code=400, detail="Está conciliada: primero quite la conciliación")
    logger.info("Deuna id=%s borrada por usuario %s (monto=%s)", p.id, user.username, p.monto)
    session.delete(p)
    session.commit()
    return {"ok": True}
