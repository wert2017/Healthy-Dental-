"""
Pruebas del webhook de Deuna.  Ejecutar desde fastapi_project/:
    python -m pytest tests -q
Usa una base SQLite en memoria; no toca la base de producción.
"""
import os
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import deuna_router  # noqa: E402
from database import get_session  # noqa: E402
from models import (PagoDeuna, DeunaHeartbeat, Sucursal, Paciente, Atencion, Pago,  # noqa: E402
                    User)

SECRETO_MAGDALENA = "clave-magdalena-test"
SECRETO_CONDADO = "clave-condado-test"
TEXTO_OK = "Juan Perez Lopez te pagó $20 desde la cta. ******5501 el 04 dic 2026"


@pytest.fixture()
def engine(monkeypatch):
    monkeypatch.setenv("DEUNA_WEBHOOK_SECRET_1", SECRETO_MAGDALENA)
    monkeypatch.setenv("DEUNA_WEBHOOK_SECRET_9", SECRETO_CONDADO)
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(eng)
    with Session(eng) as s:
        s.add(Sucursal(id=1, nombre="LA MAGDALENA"))
        s.add(Sucursal(id=9, nombre="EL CONDADO"))
        s.commit()
    deuna_router.reset_rate_limit()
    return eng


@pytest.fixture()
def client(engine):
    app = FastAPI()
    app.include_router(deuna_router.router)

    def _session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = _session
    return TestClient(app)


def _post(client, body, secreto=SECRETO_MAGDALENA, raw=None):
    headers = {"X-Webhook-Secret": secreto, "User-Agent": "macrodroid/test"}
    if raw is not None:
        headers["Content-Type"] = "application/json"
        return client.post("/api/webhooks/deuna", content=raw.encode("utf-8"), headers=headers)
    return client.post("/api/webhooks/deuna", json=body, headers=headers)


def _todos(engine):
    with Session(engine) as s:
        return s.exec(select(PagoDeuna)).all()


# --- Requisitos pedidos -------------------------------------------------------

def test_clave_incorrecta_401(client, engine):
    r = _post(client, {"app": "Deuna", "titulo": "🤑 Recibiste $20", "texto": TEXTO_OK}, secreto="mala")
    assert r.status_code == 401
    r = client.post("/api/webhooks/deuna", json={"texto": TEXTO_OK})  # sin header
    assert r.status_code == 401
    assert _todos(engine) == []


def test_pago_valido_se_guarda(client, engine):
    r = _post(client, {"app": "Deuna", "titulo": "🤑 Recibiste $20", "texto": TEXTO_OK})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    [p] = _todos(engine)
    assert p.monto == Decimal("20.00")
    assert p.cuenta_ultimos4 == "5501"
    assert p.fecha_pago == date(2026, 12, 4)
    assert p.pagador_nombre == "Juan Perez Lopez"
    assert p.estado == "nuevo"
    assert p.sucursal_id == 1
    assert p.titulo_raw == "🤑 Recibiste $20"  # emoji en UTF-8


def test_mismo_texto_dos_veces_un_solo_registro(client, engine):
    body = {"app": "Deuna", "titulo": "🤑 Recibiste $20", "texto": TEXTO_OK}
    assert _post(client, body).status_code == 200
    r2 = _post(client, body)
    assert r2.status_code == 200
    assert r2.json() == {"ok": True, "duplicado": True}
    assert len(_todos(engine)) == 1


def test_texto_no_coincide_sin_parsear(client, engine):
    r = _post(client, {"app": "Deuna", "titulo": "🤑 Recibiste $15.75", "texto": "Mensaje raro de Deuna"})
    assert r.status_code == 200
    [p] = _todos(engine)
    assert p.estado == "sin_parsear"
    assert p.monto == Decimal("15.75")  # rescatado del título


def test_monto_con_miles(client, engine):
    texto = "Maria Gomez te pagó $1,250.00 desde la cta. ****1234 el 3 dic 2026"
    assert _post(client, {"titulo": "Recibiste $1,250.00", "texto": texto}).status_code == 200
    [p] = _todos(engine)
    assert p.monto == Decimal("1250.00")
    assert p.fecha_pago == date(2026, 12, 3)


# --- Extras ----------------------------------------------------------------------

def test_cada_clinica_recibe_sus_transferencias(client, engine):
    _post(client, {"texto": TEXTO_OK}, secreto=SECRETO_MAGDALENA)
    _post(client, {"texto": TEXTO_OK}, secreto=SECRETO_CONDADO)  # mismo texto, otra clínica: no es duplicado
    assert sorted(p.sucursal_id for p in _todos(engine)) == [1, 9]


def test_json_mal_formado_no_falla(client, engine):
    raw = '{"app":"Deuna","título":"🤑 Recibiste $20","texto":"Ana "La Flaca" Ruiz te pagó $20 desde la cta. ***9876 el 04 dic 2026"}'
    r = _post(client, None, raw=raw)
    assert r.status_code == 200
    [p] = _todos(engine)
    assert p.body_raw == raw
    assert p.monto == Decimal("20.00")
    assert p.pagador_nombre == 'Ana "La Flaca" Ruiz'


@pytest.mark.parametrize("entrada, esperado", [
    ("1,00", "1.00"),
    ("20", "20.00"),
    ("20,50", "20.50"),
    ("1.250,00", "1250.00"),
    ("1,250.00", "1250.00"),
    ("1.250", "1250.00"),
    ("100", "100.00"),
    ("20.50", "20.50"),
])
def test_parse_monto_coma_decimal(entrada, esperado):
    assert deuna_router.parse_monto(entrada) == Decimal(esperado)


def test_pago_real_coma_decimal(client, engine):
    texto = "Josue Eduardo Morejon Intriago te pagó $1,00 desde la cta. ******4597 el 04 dic 2026"
    r = _post(client, {"app": "Deuna", "titulo": "🤑 Recibiste $1,00", "texto": texto})
    assert r.status_code == 200
    [p] = _todos(engine)
    assert p.monto == Decimal("1.00")
    assert p.cuenta_ultimos4 == "4597"
    assert p.fecha_pago == date(2026, 12, 4)
    assert p.estado == "nuevo"


def test_titulo_coma_decimal_cuando_texto_no_coincide(client, engine):
    _post(client, {"titulo": "🤑 Recibiste $1,00", "texto": "formato desconocido"})
    [p] = _todos(engine)
    assert p.estado == "sin_parsear" and p.monto == Decimal("1.00")


def test_parseo_unitario():
    assert deuna_router.parse_fecha("15 SET 2026") == date(2026, 9, 15)
    assert deuna_router.parse_fecha("1 ene 2027") == date(2027, 1, 1)
    d = deuna_router.parse_notificacion(None, "PEDRO TE PAGO $5 desde la cta. **0001 el 1 feb 2026")
    assert d["estado"] == "nuevo" and d["monto"] == Decimal("5.00")


def test_heartbeat(client, engine):
    r = client.post("/api/webhooks/deuna/heartbeat", json={"bateria": "85"},
                    headers={"X-Webhook-Secret": SECRETO_CONDADO})
    assert r.status_code == 200
    with Session(engine) as s:
        hb = s.get(DeunaHeartbeat, 9)
        assert hb.bateria == "85"
    assert client.post("/api/webhooks/deuna/heartbeat", json={}, headers={"X-Webhook-Secret": "x"}).status_code == 401


def test_panel_requiere_admin_y_concilia(client, engine):
    with Session(engine) as s:
        s.add(User(id=1, username="admin", hashed_password="x", role="admin"))
        s.add(User(id=2, username="rec", hashed_password="x", role="recepcion", sucursal_id=1))
        pac = Paciente(nombres="Juan", apellidos="Perez", sucursal_id=1, numero_identificacion="1", historia_clinica="HC-1")
        s.add(pac); s.commit(); s.refresh(pac)
        at = Atencion(paciente_id=pac.id, sucursal_id=1, fecha=datetime(2026, 12, 4, 10))
        s.add(at); s.commit(); s.refresh(at)
        s.add(Pago(atencion_id=at.id, forma_pago="TR", monto=Decimal("20.00"), fecha=datetime(2026, 12, 4, 10, 5)))
        s.commit()

    _post(client, {"texto": TEXTO_OK})
    secret = "super_secret_key_change_this_in_production"
    tok_admin = jwt.encode({"sub": "admin", "exp": datetime.utcnow() + timedelta(hours=1)}, secret, algorithm="HS256")
    tok_rec = jwt.encode({"sub": "rec", "exp": datetime.utcnow() + timedelta(hours=1)}, secret, algorithm="HS256")
    params = {"sucursal_id": 1, "desde": "2020-01-01", "hasta": "2030-01-01"}

    assert client.get("/api/deuna/pagos", params=params).status_code == 401
    assert client.get("/api/deuna/pagos", params=params, headers={"Authorization": f"Bearer {tok_rec}"}).status_code == 403

    h = {"Authorization": f"Bearer {tok_admin}"}
    data = client.get("/api/deuna/pagos", params=params, headers=h).json()
    [item] = data["items"]
    [sug] = item["sugerencia"]
    assert sug["tipo"] == "PAGO"

    r = client.post(f"/api/deuna/pagos/{item['id']}/conciliar", json={"tipo": "PAGO", "id": sug["id"]}, headers=h)
    assert r.status_code == 200 and r.json()["estado"] == "conciliado"
    assert r.json()["vinculos"][0]["paciente"] == "Juan Perez"


def test_borrar_solo_borra_la_notificacion(client, engine):
    with Session(engine) as s:
        s.add(User(id=1, username="admin", hashed_password="x", role="admin"))
        pac = Paciente(nombres="Ana", apellidos="Ruiz", sucursal_id=1, numero_identificacion="2", historia_clinica="HC-2")
        s.add(pac); s.commit(); s.refresh(pac)
        at = Atencion(paciente_id=pac.id, sucursal_id=1, fecha=datetime(2026, 12, 4, 10))
        s.add(at); s.commit(); s.refresh(at)
        s.add(Pago(atencion_id=at.id, forma_pago="TR", monto=Decimal("20.00"), fecha=datetime(2026, 12, 4, 10, 5)))
        s.commit()
    _post(client, {"texto": TEXTO_OK})
    tok = jwt.encode({"sub": "admin", "exp": datetime.utcnow() + timedelta(hours=1)},
                     "super_secret_key_change_this_in_production", algorithm="HS256")
    h = {"Authorization": f"Bearer {tok}"}
    [p] = _todos(engine)

    # conciliada: no se puede borrar sin quitar la conciliación
    with Session(engine) as s:
        pago_id = s.exec(select(Pago.id)).first()
    client.post(f"/api/deuna/pagos/{p.id}/conciliar", json={"tipo": "PAGO", "id": pago_id}, headers=h)
    assert client.delete(f"/api/deuna/pagos/{p.id}", headers=h).status_code == 400
    client.post(f"/api/deuna/pagos/{p.id}/desconciliar", headers=h)

    assert client.delete(f"/api/deuna/pagos/{p.id}").status_code == 401
    assert client.delete(f"/api/deuna/pagos/{p.id}", headers=h).status_code == 200
    assert _todos(engine) == []
    with Session(engine) as s:  # el pago del paciente sigue intacto
        assert s.exec(select(Pago)).one().monto == Decimal("20.00")



def test_una_transferencia_paga_dos_pacientes(client, engine):
    """$40 de un solo pagador cubre dos atenciones de $20 (p. ej. madre que paga por sus dos hijos)."""
    from models import ConciliacionDeuna
    with Session(engine) as s:
        s.add(User(id=1, username="admin", hashed_password="x", role="admin"))
        ids = []
        for i, (nom, ape) in enumerate([("Luis", "Vera Paz"), ("Sofia", "Vera Paz"), ("Otro", "Distinto")]):
            pac = Paciente(nombres=nom, apellidos=ape, sucursal_id=1, numero_identificacion=f"9{i}", historia_clinica=f"HC-9{i}")
            s.add(pac); s.commit(); s.refresh(pac)
            at = Atencion(paciente_id=pac.id, sucursal_id=1, fecha=datetime(2026, 12, 4, 10))
            s.add(at); s.commit(); s.refresh(at)
            pg = Pago(atencion_id=at.id, forma_pago="TR", monto=Decimal("20.00"), fecha=datetime(2026, 12, 4, 10, 5 + i))
            s.add(pg); s.commit(); s.refresh(pg)
            ids.append(pg.id)
    texto = "Maria Vera Paz te pagó $40,00 desde la cta. ****1111 el 04 dic 2026"
    _post(client, {"texto": texto})
    tok = jwt.encode({"sub": "admin", "exp": datetime.utcnow() + timedelta(hours=1)},
                     "super_secret_key_change_this_in_production", algorithm="HS256")
    h = {"Authorization": f"Bearer {tok}"}
    params = {"sucursal_id": 1, "desde": "2020-01-01", "hasta": "2030-01-01"}
    [item] = client.get("/api/deuna/pagos", params=params, headers=h).json()["items"]

    # sugiere la combinación de los dos hermanos (apellido coincide), no el paciente "Otro"
    assert sorted(x["id"] for x in item["sugerencia"]) == ids[:2]

    # la búsqueda manual muestra pagos de hasta $40
    cands = client.get(f"/api/deuna/pagos/{item['id']}/candidatos", headers=h).json()
    assert len(cands) == 3

    r = client.post(f"/api/deuna/pagos/{item['id']}/conciliar",
                    json={"items": [{"tipo": "PAGO", "id": ids[0]}, {"tipo": "PAGO", "id": ids[1]}]}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["estado"] == "conciliado" and len(body["vinculos"]) == 2 and body["total_vinculado"] == 40.0

    # esos pagos ya no se ofrecen para otra transferencia
    _post(client, {"texto": "Otro te pagó $20,00 desde la cta. ****2222 el 04 dic 2026"})
    otro = [x for x in client.get("/api/deuna/pagos", params=params, headers=h).json()["items"] if x["id"] != item["id"]][0]
    assert [x["id"] for x in otro["sugerencia"]] == [ids[2]]

    # quitar la conciliación borra los vínculos, no los pagos
    client.post(f"/api/deuna/pagos/{item['id']}/desconciliar", headers=h)
    with Session(engine) as s:
        assert s.exec(select(ConciliacionDeuna)).all() == []
        assert len(s.exec(select(Pago)).all()) == 3



def test_abono_por_transferencia_se_puede_conciliar(client, engine):
    """Abonos directos ('TRANSFERENCIA') y excedentes de atención ('Transferencia') aparecen como candidatos."""
    from models import HistorialAbono
    with Session(engine) as s:
        s.add(User(id=1, username="admin", hashed_password="x", role="admin"))
        pac = Paciente(nombres="Juan", apellidos="Perez Lopez", sucursal_id=1, numero_identificacion="7", historia_clinica="HC-7")
        s.add(pac); s.commit(); s.refresh(pac)
        s.add(HistorialAbono(paciente_id=pac.id, monto=Decimal("20.00"), metodo_pago="TRANSFERENCIA", fecha=datetime(2026, 12, 4, 9)))
        s.add(HistorialAbono(paciente_id=pac.id, atencion_id=None, monto=Decimal("20.00"), metodo_pago="Transferencia", fecha=datetime(2026, 12, 4, 9, 30)))
        s.commit()
    _post(client, {"texto": TEXTO_OK})
    tok = jwt.encode({"sub": "admin", "exp": datetime.utcnow() + timedelta(hours=1)},
                     "super_secret_key_change_this_in_production", algorithm="HS256")
    h = {"Authorization": f"Bearer {tok}"}
    [p] = _todos(engine)
    cands = client.get(f"/api/deuna/pagos/{p.id}/candidatos", headers=h).json()
    assert [c["tipo"] for c in cands] == ["ABONO", "ABONO"]
    r = client.post(f"/api/deuna/pagos/{p.id}/conciliar", json={"items": [{"tipo": "ABONO", "id": cands[0]["id"]}]}, headers=h)
    assert r.status_code == 200 and r.json()["vinculos"][0]["tipo"] == "ABONO"


def test_sugiere_paciente_con_deuda_si_no_hay_pago(client, engine):
    from models import AtencionDetalle
    with Session(engine) as s:
        s.add(User(id=1, username="admin", hashed_password="x", role="admin"))
        pac = Paciente(nombres="Juan", apellidos="Perez Lopez", sucursal_id=1, numero_identificacion="8", historia_clinica="HC-8")
        otro = Paciente(nombres="Carla", apellidos="Mena", sucursal_id=1, numero_identificacion="9", historia_clinica="HC-9")
        s.add(pac); s.add(otro); s.commit(); s.refresh(pac); s.refresh(otro)
        # Juan: atención de $50 de hace un mes, pagó $30 -> debe $20
        at = Atencion(paciente_id=pac.id, sucursal_id=1, fecha=datetime(2026, 11, 4, 10))
        s.add(at); s.commit(); s.refresh(at)
        s.add(AtencionDetalle(atencion_id=at.id, tratamiento_id=1, precio_unitario=Decimal("50.00"), cantidad=1))
        s.add(Pago(atencion_id=at.id, forma_pago="EF", monto=Decimal("30.00"), fecha=datetime(2026, 11, 4, 10)))
        # Carla: debe $20 pero el nombre no coincide
        at2 = Atencion(paciente_id=otro.id, sucursal_id=1, fecha=datetime(2026, 11, 20, 10))
        s.add(at2); s.commit(); s.refresh(at2)
        s.add(AtencionDetalle(atencion_id=at2.id, tratamiento_id=1, precio_unitario=Decimal("20.00"), cantidad=1))
        s.commit()
        at_id = at.id

    _post(client, {"texto": TEXTO_OK})  # Juan Perez Lopez te pagó $20
    tok = jwt.encode({"sub": "admin", "exp": datetime.utcnow() + timedelta(hours=1)},
                     "super_secret_key_change_this_in_production", algorithm="HS256")
    h = {"Authorization": f"Bearer {tok}"}
    [item] = client.get("/api/deuna/pagos", params={"sucursal_id": 1, "desde": "2020-01-01", "hasta": "2030-01-01"}, headers=h).json()["items"]
    assert item["sugerencia"] == []
    assert item["deuda_sugerida"]["atencion_id"] == at_id
    assert item["deuda_sugerida"]["saldo"] == 20.0

    deud = client.get(f"/api/deuna/pagos/{item['id']}/deudores", headers=h).json()
    assert [d["paciente"] for d in deud] == ["Juan Perez Lopez", "Carla Mena"]
    assert deud[0]["coincide_nombre"] and not deud[1]["coincide_nombre"]
