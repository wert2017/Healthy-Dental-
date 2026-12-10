import os
import json
import re
import time
# Zona horaria Ecuador (Quito) — debe ir antes de cualquier import de datetime
os.environ['TZ'] = 'America/Guayaquil'
try:
    time.tzset()  # Solo funciona en Linux/Mac (Railway usa Linux)
except AttributeError:
    pass  # Windows: no hace falta, el server local usa la hora del sistema

from fastapi import FastAPI, Depends, HTTPException, Query, status, Request, Form, UploadFile, File
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from database import engine, create_db_and_tables, get_session
from models import Paciente, Doctor, Sucursal, DoctorSucursal, Tratamiento, Atencion, AtencionDetalle, Pago, User, TratamientoEnCurso, Insumo, Receta, Proveedor, Bodega, Compra, DetalleCompra, InventarioBodega, InventarioDoctor, AuditoriaAtencion, Gasto, HistorialAbono, CategoriaGasto, Socio, SocioParticipacion, Cita, GoogleCalendarConfig, FotoPaciente, CertificadoMedico, CierreMes, ConfiguracionCierre, BitacoraAuditoria
import bitacora  # registra los eventos de auditoría general (after_flush / SQL masivo)
from cierres_service import is_periodo_cerrado, check_periodo_abierto, cerrar_periodo_manual, abrir_periodo_manual, aplicar_cierre_por_fecha, obtener_resumen_periodos
from sqlalchemy import or_
from sqlmodel import Field, Session, SQLModel, select, create_engine, Relationship
from pydantic import BaseModel
from fastapi.staticfiles import StaticFiles
from sqladmin import Admin, ModelView, BaseView, expose
from sqladmin.authentication import AuthenticationBackend
from starlette.middleware.sessions import SessionMiddleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.responses import RedirectResponse
import uvicorn
from typing import List, Optional
from pdf_historia import generar_historia_clinica_pdf
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, time
from passlib.context import CryptContext
from jose import JWTError, jwt
import secrets
import base64
from io import BytesIO
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

from sqlalchemy import func, extract

from sqlalchemy.orm import selectinload
from wtforms import SelectField, DecimalField
import wtforms
import wtforms.validators

import locale
try:
    locale.setlocale(locale.LC_TIME, 'es_ES.UTF-8')
except:
    pass # Fallback if system doesn't have it

app = FastAPI(title="Clinica HD API")

# --- CORS CONFIGURATION ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Fix for HTTPS behind proxy (Railway)
@app.middleware("http")
async def fix_proxy_headers(request: Request, call_next):
    # If the request comes through a proxy with HTTPS, force the scheme to https
    # This ensures url_for and other helpers generate https links, fixing CSS/JS issues
    if request.headers.get("x-forwarded-proto") == "https":
        request.scope["scheme"] = "https"
    response = await call_next(request)
    
    # Prevent browser caching of HTML pages so updates are immediately visible
    content_type = response.headers.get("content-type", "").lower()
    if "text/html" in content_type:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        
    return response

# --- ROUTERS ---
from inventario_router import router as inventario_router
app.include_router(inventario_router)
from deuna_router import router as deuna_router
app.include_router(deuna_router)
from tareas_router import router as tareas_router
app.include_router(tareas_router)
import google_contactos
app.include_router(google_contactos.router)

# --- AUTH SECURITY ---
SECRET_KEY = "super_secret_key_change_this_in_production"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 # 24 Hours

# Switch to pbkdf2_sha256 to avoid bcrypt/passlib version conflict on Windows
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)

# Bitácora general: identifica al usuario de cada petición (token en cabecera o cookie)
app.add_middleware(bitacora.BitacoraMiddleware, secret_key=SECRET_KEY, algorithm=ALGORITHM)

def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

async def get_current_user(request: Request, token: Optional[str] = Depends(oauth2_scheme), session: Session = Depends(get_session)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        token = request.cookies.get("access_token") or request.cookies.get("token")
    if not token:
        raise credentials_exception
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        sucursal_id_token: Optional[int] = payload.get("sucursal_id") # Read from JWT
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    
    user = session.exec(select(User).where(User.username == username)).first()
    if user is None:
        raise credentials_exception
    if not getattr(user, "activo", True):
        raise HTTPException(status_code=401, detail="Usuario deshabilitado")
    
    # CRITICAL: Overwrite the DB sucursal_id with the one from the Token
    # This allows admins to have a 'sucursal_id' in memory during their session
    if sucursal_id_token:
        user.sucursal_id = sucursal_id_token

    bitacora.marcar_usuario(user)
    return user

from sqlalchemy import text

@app.on_event("startup")
def on_startup():
    create_db_and_tables()
    
    # Auto-migration: cada columna en su propia transaccion para evitar que un fallo
    # en PostgreSQL deje la transaccion en estado abortado e impida las migraciones siguientes
    migrations = [
        "ALTER TABLE paciente ADD COLUMN sexo VARCHAR;",
        "ALTER TABLE paciente ADD COLUMN edad INTEGER;",
        "ALTER TABLE paciente ADD COLUMN ciudad VARCHAR;",
        "ALTER TABLE historialabono ADD COLUMN atencion_id INTEGER REFERENCES atencion(id);",
        "ALTER TABLE gasto ADD COLUMN socio_id INTEGER REFERENCES socio(id);",
        "ALTER TABLE doctor ADD COLUMN max_citas_simultaneas INTEGER DEFAULT 2;",
        "ALTER TABLE gasto ADD COLUMN tipo VARCHAR DEFAULT 'EGRESO';",
        "ALTER TABLE paciente ADD COLUMN ortodoncia_observacion TEXT;",
        """
        CREATE TABLE IF NOT EXISTS fotopaciente (
            id SERIAL PRIMARY KEY,
            paciente_id INTEGER REFERENCES paciente(id) ON DELETE CASCADE,
            imagen_url VARCHAR NOT NULL,
            categoria VARCHAR DEFAULT 'EXTRAORAL_FRONTAL',
            etapa VARCHAR DEFAULT 'INICIAL',
            fecha_toma VARCHAR DEFAULT '',
            notas TEXT,
            fecha_registro TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    ]

    for sql in migrations:
        try:
            with Session(engine) as session:
                session.execute(text(sql))
                session.commit()
        except Exception:
            pass

    # Migracion unica de ortodoncia_activa: si la columna es nueva, activar automaticamente pacientes con historial de ortodoncia
    try:
        with Session(engine) as session:
            session.execute(text("ALTER TABLE paciente ADD COLUMN ortodoncia_activa BOOLEAN DEFAULT FALSE;"))
            session.execute(text("""
                UPDATE paciente
                SET ortodoncia_activa = TRUE
                WHERE id IN (
                    SELECT DISTINCT a.paciente_id
                    FROM atencion a
                    JOIN atenciondetalle ad ON a.id = ad.atencion_id
                    JOIN tratamiento t ON ad.tratamiento_id = t.id
                    WHERE UPPER(t.codigo) IN ('INSTAL', 'CNTRL', 'INSAUTLIG', 'INSAUTLIGA', 'CATLIG')
                );
            """))
            session.commit()
    except Exception:
        pass

    # Migracion unica de doctor_id en paciente: asignar automaticamente el ultimo doctor que atendio al paciente
    try:
        with Session(engine) as session:
            session.execute(text("ALTER TABLE paciente ADD COLUMN doctor_id INTEGER REFERENCES doctor(id);"))
            session.execute(text("""
                UPDATE paciente p
                SET doctor_id = sub.doctor_id
                FROM (
                    SELECT DISTINCT ON (a.paciente_id) a.paciente_id, ad.doctor_id
                    FROM atencion a
                    JOIN atenciondetalle ad ON a.id = ad.atencion_id
                    WHERE ad.doctor_id IS NOT NULL
                    ORDER BY a.paciente_id, a.fecha DESC, ad.id DESC
                ) sub
                WHERE p.id = sub.paciente_id AND p.doctor_id IS NULL;
            """))
            session.commit()
    except Exception:
        pass
            
    # Create Default Admin User (If it doesn't exist)
    with Session(engine) as session:
        try:
            # Solo en una base nueva: si ya existe CUALQUIER administrador (aunque se haya
            # renombrado el usuario "admin"), no se crea el usuario por defecto admin/admin.
            user = session.exec(select(User).where(User.role == "admin")).first()
            if not user:
                print("Creating default admin user...")
                hashed = pwd_context.hash("admin")
                admin_user = User(username="admin", hashed_password=hashed, role="admin")
                session.add(admin_user)
                session.commit()
            else:
                # Do NOT reset password in production/live environments
                pass
        except Exception as e:
            session.rollback()
            print(f"Skipping admin creation error: {e}")
    
    # Re-enable safe auto-seeding of clinics if database is empty
    with Session(engine) as session:
        seed_data(session)


@app.get("/api/public/sucursales")
def list_public_sucursales(session: Session = Depends(get_session)):
    """Publicly list sucursales for the login screen."""
    return session.exec(select(Sucursal)).all()

@app.post("/token")
async def login_for_access_token(
    response: JSONResponse, 
    form_data: OAuth2PasswordRequestForm = Depends(), 
    sucursal_id: Optional[int] = Form(None), # Added for clinic selection
    session: Session = Depends(get_session)
):
    input_username = form_data.username.strip()
    user = session.exec(select(User).where(User.username.ilike(input_username))).first()
    if not user or not verify_password(form_data.password, user.hashed_password):
        bitacora.registrar_evento(session, "LOGIN_FALLIDO", {"usuario_ingresado": input_username[:100], "sucursal_id": sucursal_id},
                                  usuario=input_username[:100], usuario_id=user.id if user else None, sucursal_id=sucursal_id,
                                  tabla="user", registro_id=str(user.id) if user else None)
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    if not getattr(user, "activo", True):
        bitacora.registrar_evento(session, "LOGIN_FALLIDO", {"usuario_ingresado": input_username[:100], "motivo": "usuario deshabilitado"},
                                  usuario=user.username, usuario_id=user.id, sucursal_id=sucursal_id,
                                  tabla="user", registro_id=str(user.id))
        session.commit()
        raise HTTPException(status_code=403, detail="Tu usuario está deshabilitado. Comunícate con el administrador.")

    # Validate Sucursal selection if Provided
    final_sucursal_id = sucursal_id
    if user.role != "admin":
        if user.sucursal_id and sucursal_id and user.sucursal_id != sucursal_id:
            raise HTTPException(status_code=403, detail="No tienes acceso a esta sucursal")
        # If user has a fixed sucursal and didn't provide one, use their fixed one
        if user.sucursal_id and not sucursal_id:
            final_sucursal_id = user.sucursal_id
    
    if not final_sucursal_id:
         # For admins or users without a fixed sucursal who didn't pick one, we might need a default or error
         # Let's say we require it if available
         pass

    # Set role cookie for Admin Panel seamless access (max_age = 24h, same as JWT)
    cookie_age = ACCESS_TOKEN_EXPIRE_MINUTES * 60
    response.set_cookie(key="user_role", value=user.role, httponly=False, max_age=cookie_age, samesite="lax")
    if final_sucursal_id:
        response.set_cookie(key="sucursal_id", value=str(final_sucursal_id), httponly=False, max_age=cookie_age, samesite="lax")
    
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={
            "sub": user.username,
            "role": user.role,
            "doctor_id": user.doctor_id,
            "sucursal_id": final_sucursal_id
        }, 
        expires_delta=access_token_expires
    )
    response.set_cookie(key="access_token", value=access_token, httponly=False, max_age=cookie_age, samesite="lax")
    
    # Get Doctor Full Name if applicable
    full_name = user.username
    if user.doctor_id:
        doc = session.get(Doctor, user.doctor_id)
        if doc:
            full_name = f"{doc.nombres} {doc.apellidos}"

    sucursal_nombre = None
    if final_sucursal_id:
        suc = session.get(Sucursal, final_sucursal_id)
        if suc:
            sucursal_nombre = suc.nombre

    bitacora.registrar_evento(session, "LOGIN", {"rol": user.role, "sucursal": sucursal_nombre},
                              usuario=user.username, usuario_id=user.id, sucursal_id=final_sucursal_id,
                              tabla="user", registro_id=str(user.id))
    session.commit()

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "role": user.role,
        "doctor_id": user.doctor_id,
        "sucursal_id": final_sucursal_id,
        "sucursal_nombre": sucursal_nombre,
        "username": user.username,
        "full_name": full_name
    }

# Main redirects
@app.get("/")
def root():
    # Serve landing page if built, otherwise redirect to reception
    # Use absolute paths relative to this file to be robust
    current_dir = os.path.dirname(os.path.abspath(__file__))
    landing_index = os.path.join(current_dir, "..", "landing_page", "dist", "index.html")
    
    if os.path.exists(landing_index):
        return FileResponse(landing_index)
    
    print(f"DEBUG: Landing page not found at {landing_index}")
    return RedirectResponse("/recepcion")

# Mount React Landing Page (Assets)
current_dir = os.path.dirname(os.path.abspath(__file__))
LANDING_DIR = os.path.join(current_dir, "..", "landing_page", "dist")
if os.path.exists(LANDING_DIR):
    app.mount("/assets", StaticFiles(directory=os.path.join(LANDING_DIR, "assets")), name="assets")

# Protected Routes - Pages
@app.get("/login")
def login_page():
    return FileResponse("static/login.html")

@app.get("/recepcion", response_class=HTMLResponse)
def recepcion_page(): # Not strictly protecting the HTML serving, but the data inside will be protected. Ideally protect this too.
    # To protect HTML serving, we need to check cookie or token, but standard OAuth2 + Bearer is for API.
    # For simplicity, we serve the HTML publicly, but if you have no token, the API calls inside will fail and redirect you.
    return FileResponse("static/recepcion.html")

@app.get("/recepcion/editar/{atencion_id}", response_class=HTMLResponse)
def editar_atencion_page(atencion_id: int):
    return FileResponse("static/editar.html")

@app.get("/recepcion/imprimir/{atencion_id}", response_class=HTMLResponse)
def imprimir_atencion_page(atencion_id: int):
    return FileResponse("static/imprimir.html") 

@app.get("/gastos", response_class=HTMLResponse)
def gastos_page():
    response = FileResponse("static/gastos.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/transferencias", response_class=HTMLResponse)
def transferencias_page():
    return FileResponse("static/transferencias.html")

@app.get("/bitacora", response_class=HTMLResponse)
def bitacora_page():
    return FileResponse("static/bitacora.html")

@app.get("/api/bitacora")
def listar_bitacora(
    usuario: Optional[str] = None,
    desde: Optional[str] = None,
    hasta: Optional[str] = None,
    tabla: Optional[str] = None,
    accion: Optional[str] = None,
    registro_id: Optional[str] = None,
    buscar: Optional[str] = None,
    sucursal_id: Optional[int] = None,
    page: int = 1,
    page_size: int = 50,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user),
):
    """Bitácora general de auditoría (solo administrador)."""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador puede ver la bitácora")
    page = max(1, page)
    page_size = min(max(10, page_size), 200)

    q = select(BitacoraAuditoria)
    if usuario:
        q = q.where(BitacoraAuditoria.usuario == usuario)
    if desde:
        q = q.where(BitacoraAuditoria.fecha >= datetime.strptime(desde, "%Y-%m-%d"))
    if hasta:
        q = q.where(BitacoraAuditoria.fecha < datetime.strptime(hasta, "%Y-%m-%d") + timedelta(days=1))
    if tabla:
        q = q.where(BitacoraAuditoria.tabla == tabla)
    if accion:
        q = q.where(BitacoraAuditoria.accion == accion)
    if registro_id:
        q = q.where(BitacoraAuditoria.registro_id == registro_id.strip())
    if sucursal_id:
        q = q.where(BitacoraAuditoria.sucursal_id == sucursal_id)
    if buscar:
        q = q.where(BitacoraAuditoria.cambios.ilike(f"%{buscar.strip()}%"))

    total = session.exec(select(func.count()).select_from(q.subquery())).one()
    filas = session.exec(
        q.order_by(BitacoraAuditoria.fecha.desc(), BitacoraAuditoria.id.desc())
         .offset((page - 1) * page_size).limit(page_size)
    ).all()

    usuarios = sorted(u for u in session.exec(select(BitacoraAuditoria.usuario).distinct()).all() if u)
    tablas = sorted(t for t in session.exec(select(BitacoraAuditoria.tabla).distinct()).all() if t)

    items = []
    for f in filas:
        try:
            cambios = json.loads(f.cambios) if f.cambios else None
        except Exception:
            cambios = f.cambios
        items.append({
            "id": f.id, "fecha": f.fecha.isoformat(sep=" ", timespec="seconds") if f.fecha else None,
            "usuario": f.usuario, "usuario_id": f.usuario_id, "sucursal_id": f.sucursal_id,
            "accion": f.accion, "tabla": f.tabla, "registro_id": f.registro_id,
            "cambios": cambios, "ruta": f.ruta, "ip": f.ip,
        })
    return {"total": total, "page": page, "page_size": page_size, "items": items,
            "usuarios": usuarios, "tablas": tablas}

@app.get("/cuadre", response_class=HTMLResponse)
def cuadre_page():
    return FileResponse("static/cuadre.html")

@app.get("/admin/inventario", response_class=HTMLResponse)
def admin_inventario_page():
    return FileResponse("static/inventario.html") 

@app.get("/static/admin_dashboard.html")
@app.get("/admin_dashboard")
def admin_dashboard_fallback():
    return RedirectResponse(url="/admin") 

@app.get("/doctor/dashboard", response_class=HTMLResponse)
def doctor_dashboard_page():
     return FileResponse("static/doctor_dashboard.html") 

@app.get("/fotos", response_class=HTMLResponse)
@app.get("/static/fotos.html", response_class=HTMLResponse)
def fotos_page():
    return FileResponse("static/fotos.html")

@app.get("/api/fotos/pacientes-recientes")
def get_pacientes_recientes_fotos(
    q: str = "",
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    statement = select(Paciente).where(Paciente.activo == True)
    if user.sucursal_id:
        statement = statement.where(Paciente.sucursal_id == user.sucursal_id)
    
    if q and q.strip():
        terms = q.strip().split()
        for term in terms:
            t = f"%{term}%"
            statement = statement.where(
                (Paciente.nombres.ilike(t)) |
                (Paciente.apellidos.ilike(t)) |
                (Paciente.numero_identificacion.ilike(t)) |
                (Paciente.historia_clinica.ilike(t)) |
                (Paciente.razon_social.ilike(t))
            )
        statement = statement.order_by(Paciente.nombres.asc()).limit(50)
    else:
        statement = statement.order_by(Paciente.fecha_creacion.desc()).limit(50)

    pacientes = session.exec(statement).all()
    
    result = []
    for p in pacientes:
        fotos_count = len(p.fotos) if p.fotos else 0
        result.append({
            "id": p.id,
            "historia_clinica": p.historia_clinica,
            "nombre_mostrar": p.nombre_mostrar,
            "numero_identificacion": p.numero_identificacion,
            "telefono": p.telefono,
            "total_fotos": fotos_count,
        })
    return result


@app.get("/api/pacientes/{paciente_id}/fotos")
def get_paciente_fotos(paciente_id: int, session: Session = Depends(get_session)):
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    
    fotos = session.exec(select(FotoPaciente).where(FotoPaciente.paciente_id == paciente_id).order_by(FotoPaciente.fecha_registro.desc())).all()
    
    return {
        "paciente": {
            "id": paciente.id,
            "nombre_mostrar": paciente.nombre_mostrar,
            "historia_clinica": paciente.historia_clinica,
            "numero_identificacion": paciente.numero_identificacion,
            "telefono": paciente.telefono,
        },
        "fotos": [
            {
                "id": f.id,
                "imagen_url": f.imagen_url,
                "categoria": f.categoria,
                "etapa": f.etapa,
                "fecha_toma": f.fecha_toma or f.fecha_registro.strftime("%Y-%m-%d"),
                "notas": f.notas,
                "fecha_registro": f.fecha_registro.strftime("%Y-%m-%d %H:%M"),
            }
            for f in fotos
        ]
    }

@app.post("/api/pacientes/{paciente_id}/fotos")
async def upload_paciente_foto(
    paciente_id: int,
    file: UploadFile = File(...),
    categoria: str = Form("EXTRAORAL_FRONTAL"),
    etapa: str = Form("INICIAL"),
    fecha_toma: str = Form(""),
    notas: Optional[str] = Form(None),
    session: Session = Depends(get_session)
):
    try:
        paciente = session.get(Paciente, paciente_id)
        if not paciente:
            raise HTTPException(status_code=404, detail="Paciente no encontrado")

        contents = await file.read()
        mime_type = file.content_type or "image/jpeg"

        # Optimizar imagen con PIL si está disponible
        if HAS_PIL and len(contents) > 0:
            try:
                img = Image.open(BytesIO(contents))
                if img.mode in ("RGBA", "P"):
                    img = img.convert("RGB")
                img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
                buffer = BytesIO()
                img.save(buffer, format="JPEG", quality=82, optimize=True)
                contents = buffer.getvalue()
                mime_type = "image/jpeg"
            except Exception as pe:
                print(f"Advertencia optimización PIL: {pe}")

        # Guardar en Base64 dentro de la base de datos PostgreSQL (persistencia permanente en Railway)
        encoded = base64.b64encode(contents).decode("utf-8")
        imagen_url = f"data:{mime_type};base64,{encoded}"

        # Guardar copia de respaldo local en static/uploads/fotos/
        try:
            upload_dir = os.path.join("static", "uploads", "fotos")
            os.makedirs(upload_dir, exist_ok=True)
            orig_filename = getattr(file, 'filename', None) or "foto.jpg"
            ext = os.path.splitext(orig_filename)[1] or ".jpg"
            timestamp_str = int(datetime.now().timestamp())
            filename = f"p{paciente_id}_{timestamp_str}_{secrets.token_hex(4)}{ext}"
            filepath = os.path.join(upload_dir, filename)
            with open(filepath, "wb") as f:
                f.write(contents)
        except Exception as fe:
            print(f"Advertencia copia local: {fe}")
        
        nueva_foto = FotoPaciente(
            paciente_id=paciente_id,
            imagen_url=imagen_url,
            categoria=categoria,
            etapa=etapa,
            fecha_toma=fecha_toma or datetime.now().strftime("%Y-%m-%d"),
            notas=notas
        )
        session.add(nueva_foto)
        session.commit()
        session.refresh(nueva_foto)

        return {
            "ok": True,
            "foto": {
                "id": nueva_foto.id,
                "imagen_url": nueva_foto.imagen_url,
                "categoria": nueva_foto.categoria,
                "etapa": nueva_foto.etapa,
                "fecha_toma": nueva_foto.fecha_toma,
                "notas": nueva_foto.notas
            }
        }

    except Exception as e:
        session.rollback()
        print(f"ERROR al subir foto paciente {paciente_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Error al guardar foto: {str(e)}")


@app.delete("/api/fotos/{foto_id}")
def delete_paciente_foto(foto_id: int, session: Session = Depends(get_session)):
    foto = session.get(FotoPaciente, foto_id)
    if not foto:
        raise HTTPException(status_code=404, detail="Foto no encontrada")
    
    try:
        if foto.imagen_url.startswith("/static/"):
            rel_path = foto.imagen_url.lstrip("/")
            if os.path.exists(rel_path):
                os.remove(rel_path)
    except Exception:
        pass

    session.delete(foto)
    session.commit()
    return {"ok": True}



class SafeDecimalField(DecimalField):
    def process_formdata(self, valuelist):
        if valuelist:
            val = valuelist[0].strip()
            if not val:
                self.data = Decimal("0.0")
            else:
                try:
                    self.data = Decimal(val)
                except (InvalidOperation, ValueError) as e:
                    self.data = None
                    raise ValueError(self.gettext('Not a valid decimal value.')) from e

# --- ADMIN VIEWS ---
def _normalizar_celular(v):
    """Limpia el celular: Ecuador queda como 09XXXXXXXX; extranjero como +<código><número>.
    +593 9XXXXXXXX / 00593... se convierten al formato local 09XXXXXXXX."""
    if not isinstance(v, str):
        return v
    v = v.strip()
    internacional = v.startswith("+") or v.startswith("00")
    d = re.sub(r"\D", "", v)
    if internacional and d.startswith("00"):
        d = d[2:]
    if d.startswith("593") and len(d) == 12:
        return "0" + d[3:]
    if internacional:
        return "+" + d
    return d


def _validar_celular(form, field):
    v = field.data or ""
    if v.startswith("+"):
        if not re.fullmatch(r"\+[1-9]\d{7,14}", v):
            raise wtforms.validators.ValidationError(
                "Número extranjero inválido. Escríbelo con + y el código del país, ej: +1 305 555 1234")
        return
    if not re.fullmatch(r"09\d{8}", v):
        raise wtforms.validators.ValidationError(
            "Formato inválido. Celular de Ecuador: 10 dígitos que empiezan con 09, ej: 0991234567. "
            "Si es extranjero, escríbelo con + y el código del país.")


class PacienteAdmin(ModelView, model=Paciente):
    name = "Paciente"
    name_plural = "Pacientes"
    icon = "fa-solid fa-user"
    
    # List View configuration
    column_list = [Paciente.historia_clinica, Paciente.numero_identificacion, Paciente.nombres, Paciente.apellidos, Paciente.telefono, Paciente.doctor, Paciente.saldo_favor, Paciente.ortodoncia_activa]
    column_searchable_list = [Paciente.nombres, Paciente.apellidos, Paciente.numero_identificacion]
    column_labels = {
        Paciente.doctor: "Doctor Asignado",
        Paciente.ortodoncia_activa: "Ortodoncia Activa",
        Paciente.ortodoncia_observacion: "Observación Ortodoncia"
    }
    
    # Form Configuration (Create/Edit)
    form_columns = [
        Paciente.historia_clinica,
        Paciente.nombres,
        Paciente.apellidos,
        Paciente.edad,
        Paciente.sexo,
        Paciente.tipo_identificacion,
        Paciente.numero_identificacion,
        Paciente.razon_social,
        Paciente.telefono,
        Paciente.email,
        Paciente.doctor,
        # saldo_favor NO es editable aquí: la billetera solo cambia por
        # recargas/devoluciones/pagos, que dejan HistorialAbono y auditoría.
        Paciente.ortodoncia_activa,
        Paciente.ortodoncia_observacion
    ]

    # Restrict choices for Dropdowns
    form_overrides = {
        "tipo_identificacion": SelectField,
        "sexo": SelectField,
    }
    form_widget_args = {}
    form_args = {
        "tipo_identificacion": {
            "choices": [("CEDULA", "CEDULA"), ("RUC", "RUC"), ("S/N", "S/N")],
            "label": "Tipo Identificacion"
        },
        "sexo": {
            "choices": [("", "-- Seleccionar --"), ("Masculino", "Masculino"), ("Femenino", "Femenino"), ("Otro", "Otro")],
            "label": "Sexo / Género",
            "validators": [wtforms.validators.Optional()]
        },
        "edad": {
            "label": "Edad",
            "validators": [wtforms.validators.Optional()]
        },
        "historia_clinica": {
            "label": "Historia Clínica / Ficha",
            "validators": [wtforms.validators.Optional()]
        },
        "apellidos": {
            "validators": [wtforms.validators.Optional()]
        },
        "numero_identificacion": {
            "validators": [wtforms.validators.Optional()]
        },
        "telefono": {
            "label": "Celular (obligatorio)",
            "description": "Formato Ecuador: 0999999999 (10 dígitos, empieza con 09). Si es extranjero, con + y código de país, ej: +1 305 555 1234",
            "filters": [_normalizar_celular],
            "validators": [
                wtforms.validators.InputRequired(message="El celular es obligatorio."),
                _validar_celular,
                wtforms.validators.NoneOf(["0999999999", "0900000000"], message="Ingresa el celular real del paciente, no un número de relleno."),
            ],
            "render_kw": {"placeholder": "0999999999", "maxlength": "20", "inputmode": "tel", "required": True},
        },
        "ortodoncia_activa": {
            "label": "Paciente de Ortodoncia Activo",
            "validators": [wtforms.validators.Optional()]
        },
        "ortodoncia_observacion": {
            "label": "Observación Ortodoncia (Motivo de inactividad / retiro)",
            "validators": [wtforms.validators.Optional()]
        }
    }

    def list_query(self, request: Request):
        stmt = super().list_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.where(Paciente.sucursal_id == sucursal_id)
        return stmt

    def count_query(self, request: Request):
        stmt = super().count_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.where(Paciente.sucursal_id == sucursal_id)
        return stmt

    # We explicitly exclude 'atenciones' and 'fecha_creacion' from the form

    async def after_model_change(self, data, model, is_created, request: Request):
        # Crea / actualiza el contacto en la cuenta de Google del WhatsApp (en segundo plano)
        google_contactos.programar_sync(model.id)

    async def on_model_change(self, data, model, is_created, request: Request):
        from sqlmodel import Session, select
        import uuid
        
        # 1. Ensure the patient belongs to the current admin's branch
        admin_sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        if is_created and not model.sucursal_id:
            model.sucursal_id = admin_sucursal_id
        
        # Default missing values to bypass DB constraints safely
        if not data.get('tipo_identificacion'):
            data['tipo_identificacion'] = "S/N"
            model.tipo_identificacion = "S/N"
        if not data.get('numero_identificacion'):
            generated = f"SD-{str(uuid.uuid4())[:8]}"
            data['numero_identificacion'] = generated
            model.numero_identificacion = generated
        if not data.get('apellidos'):
            data['apellidos'] = ""
            model.apellidos = ""
        if not data.get('telefono'):
            data['telefono'] = ""
            model.telefono = ""
        
        # 2. Auto-generate Clinical History Number if missing (supports manual override)
        if not model.historia_clinica or str(model.historia_clinica).strip() == "":
            from database import engine as db_engine
            with Session(db_engine) as session:
                # Find the Sucursal to get prefix
                from models import Sucursal
                suc = session.get(Sucursal, model.sucursal_id)
                prefix = suc.nombre[:3].upper().strip() if suc and len(suc.nombre) >= 3 else "GEN"
                
                # Find the highest HC number already used for THIS branch specifically
                # to avoid jumping to a global ID that belongs to other branches.
                existing_hcs = session.exec(
                    select(Paciente.historia_clinica)
                    .where(Paciente.sucursal_id == model.sucursal_id)
                    .where(Paciente.historia_clinica.ilike(f"HC-{prefix}%-%"))
                ).all()
                max_num = 0
                for hc in existing_hcs:
                    try:
                        num = int(hc.split("-")[-1])
                        if num > max_num:
                            max_num = num
                    except (ValueError, IndexError):
                        pass
                new_number = max_num + 1

                model.historia_clinica = f"HC-{prefix}-{new_number:04d}"

class DoctorAdmin(ModelView, model=Doctor):
    name = "Doctor"
    name_plural = "Doctores"
    column_list = [Doctor.apellidos, Doctor.nombres, Doctor.cedula, Doctor.sucursales, Doctor.max_citas_simultaneas, Doctor.activo]
    form_columns = [Doctor.nombres, Doctor.apellidos, Doctor.cedula, Doctor.telefono, Doctor.email, Doctor.sucursales, Doctor.max_citas_simultaneas, Doctor.activo]
    column_labels = {"sucursales": "Sucursales de Atención"}
    form_args = {
        "max_citas_simultaneas": {
            "label": "Máximo Citas Simultáneas",
            "default": 2
        },
        "sucursales": {
            "label": "Sucursales de Atención (Seleccionar una o varias)"
        }
    }

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"
    
    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def list_query(self, request: Request):
        stmt = super().list_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.outerjoin(DoctorSucursal, Doctor.id == DoctorSucursal.doctor_id).where(
            or_(
                Doctor.sucursal_id == sucursal_id,
                Doctor.sucursal_id == None,
                DoctorSucursal.sucursal_id == sucursal_id
            )
        ).distinct()
        return stmt

    def count_query(self, request: Request):
        stmt = super().count_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.outerjoin(DoctorSucursal, Doctor.id == DoctorSucursal.doctor_id).where(
            or_(
                Doctor.sucursal_id == sucursal_id,
                Doctor.sucursal_id == None,
                DoctorSucursal.sucursal_id == sucursal_id
            )
        ).distinct()
        return stmt

    async def on_model_change(self, data, model, is_created, request: Request):
        admin_sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        if is_created and not model.sucursal_id:
            model.sucursal_id = admin_sucursal_id

class SucursalAdmin(ModelView, model=Sucursal):
    column_list = [Sucursal.nombre, Sucursal.direccion, Sucursal.telefono, Sucursal.fondo_caja, Sucursal.fondo_banco]
    form_columns = [Sucursal.nombre, Sucursal.direccion, Sucursal.telefono, Sucursal.fondo_caja, Sucursal.fondo_banco]
    icon = "fa-solid fa-building"

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"
    
    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

class UserAdmin(ModelView, model=User):
    name = "Usuario"
    name_plural = "Usuarios"
    icon = "fa-solid fa-users-gear"
    can_create = True
    can_edit = True
    can_delete = True

    column_list = [User.username, User.role, User.sucursal, User.doctor, User.activo]
    form_columns = [User.username, User.hashed_password, User.role, User.sucursal, User.doctor, User.activo]
    column_default_sort = [(User.activo, True), (User.username, False)]

    column_labels = {"hashed_password": "Contraseña", "activo": "Activo (puede ingresar)", "username": "Usuario",
                     "role": "Rol", "sucursal": "Clínica", "doctor": "Doctor"}
    form_overrides = {"hashed_password": wtforms.PasswordField, "role": SelectField}
    form_args = {
        "hashed_password": {"label": "Contraseña (dejar en blanco para no cambiar)",
                            "validators": [wtforms.validators.Optional()],
                            "render_kw": {"required": False, "autocomplete": "new-password"}},
        "role": {
            "label": "Rol",
            "choices": [("admin", "Admin"), ("recepcion", "Recepción"), ("doctor", "Doctor")],
            "coerce": str,
        },
    }

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    async def on_model_change(self, data, model, is_created, request: Request):
        # No permitir que un administrador se deshabilite a sí mismo ni dejar el sistema sin administradores activos
        if not is_created and "activo" in data and not data.get("activo") and getattr(model, "activo", True):
            actor = bitacora.actor_actual().get("usuario")
            if actor and actor.lower() == (model.username or "").lower():
                raise ValueError("No puedes deshabilitar tu propio usuario.")
            if model.role == "admin":
                with Session(engine) as s:
                    otros = s.exec(select(func.count()).select_from(User).where(
                        User.role == "admin", User.activo == True, User.id != model.id)).one()  # noqa: E712
                if not otros:
                    raise ValueError("Debe quedar al menos un administrador activo.")
        pw = data.get("hashed_password", "")
        if is_created and not pw:
            raise ValueError("Escribe una contraseña para el usuario nuevo.")
        if pw:
            data["hashed_password"] = pwd_context.hash(pw)
        elif not is_created:
            # Edición sin cambio de contraseña: restaurar el hash actual
            data["hashed_password"] = model.hashed_password

class TratamientoAdmin(ModelView, model=Tratamiento):
    column_list = [Tratamiento.codigo, Tratamiento.nombre, Tratamiento.precio_base, Tratamiento.activo]
    form_columns = [Tratamiento.codigo, Tratamiento.nombre, Tratamiento.precio_base, Tratamiento.activo]

class AtencionAdmin(ModelView, model=Atencion):
    name = "Atención"
    name_plural = "Atenciones"
    icon = "fa-solid fa-notes-medical"
    column_list = [Atencion.id, Atencion.fecha, Atencion.paciente, Atencion.doctor, Atencion.estado, Atencion.validado]
    column_details_list = [Atencion.id, Atencion.fecha, Atencion.paciente, Atencion.doctor, Atencion.estado, Atencion.validado, Atencion.observaciones, Atencion.detalles, Atencion.pagos]
    can_create = True
    form_columns = [Atencion.fecha, Atencion.paciente, Atencion.doctor, Atencion.observaciones]

    def is_accessible(self, request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    async def on_model_change(self, data, model, is_created, request: Request):
        fecha_target = data.get("fecha") or getattr(model, "fecha", None)
        with Session(engine) as session:
            cerrado, msg = is_periodo_cerrado(session, fecha_target)
            if cerrado:
                raise ValueError(msg)
        if is_created:
            sucursal_id = request.cookies.get("sucursal_id")
            if sucursal_id:
                data["sucursal_id"] = int(sucursal_id)

    async def on_model_delete(self, model, request: Request):
        with Session(engine) as session:
            cerrado, msg = is_periodo_cerrado(session, model.fecha)
            if cerrado:
                raise ValueError(msg)

class AtencionDetalleAdmin(ModelView, model=AtencionDetalle):
    name = "Detalle de Atención"
    name_plural = "Detalles de Atenciones"
    icon = "fa-solid fa-list-check"
    column_list = [AtencionDetalle.id, AtencionDetalle.atencion_id, AtencionDetalle.tratamiento, AtencionDetalle.doctor, AtencionDetalle.cantidad, AtencionDetalle.precio_unitario]
    form_columns = [AtencionDetalle.atencion, AtencionDetalle.tratamiento, AtencionDetalle.doctor, AtencionDetalle.cantidad, AtencionDetalle.precio_unitario, AtencionDetalle.porcentaje_comision]
    # Solo lectura: los cambios se hacen desde la app (editar atención), que deja auditoría
    can_create = False
    can_edit = False
    can_delete = False

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    async def on_model_change(self, data, model, is_created, request: Request):
        with Session(engine) as session:
            atencion_id = data.get("atencion_id") or getattr(model, "atencion_id", None)
            if atencion_id:
                atencion = session.get(Atencion, atencion_id)
                if atencion:
                    cerrado, msg = is_periodo_cerrado(session, atencion.fecha)
                    if cerrado:
                        raise ValueError(msg)

    async def on_model_delete(self, model, request: Request):
        with Session(engine) as session:
            atencion = session.get(Atencion, model.atencion_id)
            if atencion:
                cerrado, msg = is_periodo_cerrado(session, atencion.fecha)
                if cerrado:
                    raise ValueError(msg)

class PagoAdmin(ModelView, model=Pago):
    column_list = [Pago.id, Pago.forma_pago, Pago.monto, Pago.atencion_id]
    # Solo lectura: los pagos se modifican desde la app, que ajusta billetera y deja auditoría
    can_create = False
    can_edit = False
    can_delete = False

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    async def on_model_change(self, data, model, is_created, request: Request):
        fecha_target = data.get("fecha") or getattr(model, "fecha", None)
        with Session(engine) as session:
            cerrado, msg = is_periodo_cerrado(session, fecha_target)
            if cerrado:
                raise ValueError(msg)

    async def on_model_delete(self, model, request: Request):
        with Session(engine) as session:
            cerrado, msg = is_periodo_cerrado(session, model.fecha)
            if cerrado:
                raise ValueError(msg)

# --- ADMIN HELPERS ---
from markupsafe import Markup

class InsumoAdmin(ModelView, model=Insumo):
    column_list = [Insumo.codigo, Insumo.nombre, Insumo.categoria, Insumo.precio, Insumo.unidad_medida, Insumo.tiene_iva, Insumo.stock_actual, Insumo.proveedor]
    form_columns = [Insumo.codigo, Insumo.nombre, Insumo.descripcion, Insumo.categoria, Insumo.precio, Insumo.unidad_medida, Insumo.tiene_iva, Insumo.iva_porcentaje, Insumo.stock_actual, Insumo.stock_minimo, Insumo.proveedor]
    icon = "fa-solid fa-boxes-stacked"

    # Visual Alert for Low Stock (Temporarily Disabled)
    # def stock_formatter(view, context, model, name):
    #     try:
    #         val = model.stock_actual if model.stock_actual is not None else 0
    #         min_val = model.stock_minimo if model.stock_minimo is not None else 0
    #         
    #         if val <= min_val:
    #             return Markup(f'<span style="color: red; font-weight: bold;">{val} (Bajo)</span>')
    #         return str(val)
    #     except Exception:
    #         return str(model.stock_actual)

    # column_formatters = {
    #     "stock_actual": stock_formatter
    # }

class RecetaAdmin(ModelView, model=Receta):
    name = "Receta (Configuración)"
    name_plural = "Configuración de Recetas"
    column_list = [Receta.tratamiento, Receta.insumo, Receta.cantidad_requerida]
    icon = "fa-solid fa-prescription-bottle-medical"

class ProveedorAdmin(ModelView, model=Proveedor):
    column_list = [Proveedor.ruc, Proveedor.nombre, Proveedor.contacto, Proveedor.telefono, Proveedor.email, Proveedor.direccion, Proveedor.activo]
    form_columns = [Proveedor.ruc, Proveedor.nombre, Proveedor.contacto, Proveedor.telefono, Proveedor.email, Proveedor.direccion, Proveedor.activo]
    icon = "fa-solid fa-truck"

class InventarioBodegaAdmin(ModelView, model=InventarioBodega):
    name = "Stock por Bodega"
    name_plural = "Stock Bodegas"
    column_list = [InventarioBodega.bodega, InventarioBodega.insumo, InventarioBodega.stock_actual]
    form_columns = [InventarioBodega.bodega, InventarioBodega.insumo, InventarioBodega.stock_actual, InventarioBodega.stock_minimo]
    icon = "fa-solid fa-store"

class InventarioDoctorAdmin(ModelView, model=InventarioDoctor):
    name = "Stock Personal (Doctor)"
    name_plural = "Stock Personal Doctores"
    column_list = ["doctor", "insumo", "stock_actual"]
    icon = "fa-solid fa-user-doctor"

class CategoriaGastoAdmin(ModelView, model=CategoriaGasto):
    name = "Categoría de Gasto"
    name_plural = "Categorías de Gasto"
    column_list = [CategoriaGasto.nombre, CategoriaGasto.activo]
    form_columns = [CategoriaGasto.nombre, CategoriaGasto.activo]
    icon = "fa-solid fa-tags"

    def is_accessible(self, request):
        return request.cookies.get("user_role") == "admin"


class SocioAdmin(ModelView, model=Socio):
    name = "Socio"
    name_plural = "Socios"
    column_list = ["id", "nombre", "sucursal", "porcentaje_base", "saldo_inicial_utilidades", "activo"]
    form_columns = ["nombre", "sucursal", "porcentaje_base", "saldo_inicial_utilidades", "activo"]
    icon = "fa-solid fa-people-group"

    def is_accessible(self, request):
        return request.cookies.get("user_role") == "admin"

    def list_query(self, request: Request):
        stmt = super().list_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.where(Socio.sucursal_id == sucursal_id)
        return stmt

    def count_query(self, request: Request):
        stmt = super().count_query(request)
        sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        stmt = stmt.where(Socio.sucursal_id == sucursal_id)
        return stmt

    async def on_model_change(self, data, model, is_created, request: Request):
        admin_sucursal_id = int(request.cookies.get("sucursal_id", "1"))
        if is_created and not model.sucursal_id:
            model.sucursal_id = admin_sucursal_id


class SocioParticipacionAdmin(ModelView, model=SocioParticipacion):
    name = "Participación de Socio"
    name_plural = "Participaciones de Socios"
    column_list = ["id", "socio", "anio", "mes", "porcentaje"]
    form_columns = ["socio", "anio", "mes", "porcentaje"]
    icon = "fa-solid fa-chart-pie"

    def is_accessible(self, request):
        return request.cookies.get("user_role") == "admin"

class MovimientosLink(BaseView):
    name = "Registro de Compra / Factura de Proveedor"
    icon = "fa-solid fa-file-invoice-dollar"
    
    @expose("/movimientos", methods=["GET"])
    def movements_page(self, request):
        return RedirectResponse(url="/static/inventario.html")

class CierresMesLink(BaseView):
    name = "Cierres de Mes"
    icon = "fa-solid fa-lock"

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    @expose("/cierres-mes", methods=["GET"])
    def cierres_page(self, request: Request):
        return RedirectResponse(url="/static/cierres_mes.html")

class BitacoraLink(BaseView):
    name = "Bitácora de Auditoría"
    icon = "fa-solid fa-clipboard-list"

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    @expose("/bitacora", methods=["GET"])
    def bitacora_link_page(self, request: Request):
        return RedirectResponse(url="/bitacora")

class ContactosGoogleLink(BaseView):
    name = "Contactos Google"
    icon = "fa-brands fa-google"

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    @expose("/contactos-google", methods=["GET"])
    def contactos_google_page(self, request: Request):
        return RedirectResponse(url="/google-contactos")

class TransferenciasLink(BaseView):
    name = "Transferencias Deuna"
    icon = "fa-solid fa-building-columns"

    def is_accessible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    def is_visible(self, request: Request) -> bool:
        return request.cookies.get("user_role") == "admin"

    @expose("/transferencias", methods=["GET"])
    def transferencias_page(self, request: Request):
        return RedirectResponse(url="/transferencias")

# --- APP STARTUP & SEEDING ---
def seed_data(session: Session):
    # Seed Treatments
    if not session.exec(select(Tratamiento)).first():
        tratamientos = [
            Tratamiento(codigo="LDC", nombre="Lente de contacto", precio_base=150.00),
            Tratamiento(codigo="CAR", nombre="Carilla", precio_base=80.00),
            Tratamiento(codigo="BLA", nombre="Blanqueamiento", precio_base=120.00),
            Tratamiento(codigo="LIM", nombre="Limpieza", precio_base=30.00),
            Tratamiento(codigo="CAL", nombre="Calza", precio_base=40.00),
            Tratamiento(codigo="COR", nombre="Corona", precio_base=200.00),
            Tratamiento(codigo="EXT", nombre="Extraccion", precio_base=25.00),
            Tratamiento(codigo="END", nombre="Endodoncia", precio_base=180.00),
            Tratamiento(codigo="PRO", nombre="Protesis", precio_base=350.00),
        ]
        for t in tratamientos:
            session.add(t)
        print("SEED: Tratamientos agregados.")

    # Seed Doctors
    if not session.exec(select(Doctor)).first():
        doctores = [
            Doctor(nombres="Juan", apellidos="Perez", cedula="0900000001", telefono="0991234567"),
            Doctor(nombres="Ana", apellidos="Gomez", cedula="0900000002", telefono="0997654321"),
        ]
        for d in doctores:
            session.add(d)
        print("SEED: Doctores agregados.")

    # Seed Patients
    if not session.exec(select(Paciente)).first():
        pacientes = [
            Paciente(nombres="Carlos", apellidos="Ruiz", numero_identificacion="0999999999", tipo_identificacion="CEDULA", telefono="0987654321", email="carlos@example.com", historia_clinica="HC-1001"),
            Paciente(nombres="Maria", apellidos="Lopez", numero_identificacion="0988888888", tipo_identificacion="CEDULA", telefono="0911223344", email="maria@example.com", historia_clinica="HC-1002"),
            Paciente(nombres="Jose", apellidos="Vera", numero_identificacion="0977777777", tipo_identificacion="CEDULA", telefono="0955667788", email="jose@example.com", historia_clinica="HC-1003"),
        ]
        for p in pacientes:
            session.add(p)
        print("SEED: Pacientes agregados.")
    
    # Seed expense categories
    if not session.exec(select(CategoriaGasto)).first():
        categorias_default = [
            CategoriaGasto(nombre="GENERAL"),
            CategoriaGasto(nombre="NÓMINA"),
            CategoriaGasto(nombre="SUELDO FIJO"),
            CategoriaGasto(nombre="COMISIONES"),
            CategoriaGasto(nombre="INSUMOS"),
            CategoriaGasto(nombre="MANTENIMIENTO"),
            CategoriaGasto(nombre="RETIRO SOCIOS"),
            CategoriaGasto(nombre="SERVICIOS BÁSICOS"),
            CategoriaGasto(nombre="OTROS"),
        ]
        for c in categorias_default:
            session.add(c)
        session.commit()
        print("SEED: Categorías de gasto agregadas.")
    else:
        # Ensure SUELDO FIJO and COMISIONES exist even on existing installs
        for nombre_nuevo in ["SUELDO FIJO", "COMISIONES"]:
            if not session.exec(select(CategoriaGasto).where(CategoriaGasto.nombre == nombre_nuevo)).first():
                session.add(CategoriaGasto(nombre=nombre_nuevo))
        session.commit()

    session.commit()

# Startup event merged into the primary on_startup handler above
# @app.on_event("startup")
# def on_startup_redundant():
#     create_db_and_tables()
#     with Session(engine) as session:
#         seed_data(session)

# --- ADMIN SETUP ---
current_dir = os.path.dirname(os.path.abspath(__file__))
templates_path = os.path.join(current_dir, "templates")

admin = Admin(app, engine, title="Admin - Clínica HD", templates_dir=templates_path)
# admin.add_view(BackToReception) # Custom view removed in favor of template override
admin.add_view(PacienteAdmin)
admin.add_view(DoctorAdmin)
admin.add_view(TratamientoAdmin)
admin.add_view(AtencionAdmin)
admin.add_view(AtencionDetalleAdmin)
admin.add_view(PagoAdmin)
admin.add_view(SucursalAdmin) 
admin.add_view(InsumoAdmin)
admin.add_view(ProveedorAdmin)
admin.add_view(InventarioBodegaAdmin)
admin.add_view(InventarioDoctorAdmin)
admin.add_view(UserAdmin)
admin.add_view(MovimientosLink)
admin.add_view(CierresMesLink)
admin.add_view(TransferenciasLink)
admin.add_view(BitacoraLink)
admin.add_view(ContactosGoogleLink)
admin.add_view(RecetaAdmin)
admin.add_view(CategoriaGastoAdmin)
admin.add_view(SocioAdmin)
admin.add_view(SocioParticipacionAdmin)

# --- CATEGORÍAS DE GASTO ---
@app.get("/api/categorias-gasto")
def list_categorias_gasto(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    cats = session.exec(
        select(CategoriaGasto)
        .where(CategoriaGasto.activo == True)
        .where(CategoriaGasto.nombre != "RETIRO SOCIOS")
        .order_by(CategoriaGasto.nombre)
    ).all()
    return [{"id": c.id, "nombre": c.nombre} for c in cats]

# --- MÓDULO DE CIERRES DE MES Y PERIODOS CONTABLES ---
class AplicarFechaCierreSchema(BaseModel):
    fecha_corte: str
    cerrar_todos_anteriores: bool = True
    activar_bloqueo_permanente: bool = True
    sucursal_id: Optional[int] = None

class CerrarMesSchema(BaseModel):
    anio: int
    mes: int
    notas: Optional[str] = None
    sucursal_id: Optional[int] = None

class AbrirMesSchema(BaseModel):
    anio: int
    mes: int
    password: str
    motivo: Optional[str] = None
    sucursal_id: Optional[int] = None

@app.get("/api/cierres-mes")
def get_cierres_mes(
    anio: Optional[int] = None,
    sucursal_id: Optional[int] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado. Solo administradores pueden gestionar cierres de mes.")
    target_suc = sucursal_id or user.sucursal_id or 1
    return obtener_resumen_periodos(session, anio, sucursal_id=target_suc)

@app.post("/api/cierres-mes/aplicar-fecha")
def post_aplicar_fecha_cierre(
    data: AplicarFechaCierreSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado. Solo administradores pueden configurar cierres de mes.")

    from cierres_service import parse_fecha
    fecha_dt = parse_fecha(data.fecha_corte)
    if not fecha_dt:
        raise HTTPException(status_code=400, detail="Formato de fecha de corte inválido. Use YYYY-MM-DD")

    target_suc = data.sucursal_id or user.sucursal_id or 1
    suc = session.get(Sucursal, target_suc)
    suc_nombre = suc.nombre.strip() if suc else "Sucursal"

    afectados, config = aplicar_cierre_por_fecha(
        session=session,
        fecha_corte=fecha_dt,
        user_id=user.id,
        cerrar_todos_anteriores=data.cerrar_todos_anteriores,
        activar_bloqueo_permanente=data.activar_bloqueo_permanente,
        sucursal_id=target_suc
    )

    return {
        "status": "ok",
        "message": f"Cierre aplicado en {suc_nombre} hasta el {fecha_dt.strftime('%d/%m/%Y')}. {afectados} periodos actualizados.",
        "meses_afectados": afectados,
        "fecha_corte": fecha_dt.isoformat()
    }

@app.post("/api/cierres-mes/cerrar")
def post_cerrar_mes(
    data: CerrarMesSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado. Solo administradores pueden cerrar meses.")

    target_suc = data.sucursal_id or user.sucursal_id or 1
    suc = session.get(Sucursal, target_suc)
    suc_nombre = suc.nombre.strip() if suc else "Sucursal"

    cierre = cerrar_periodo_manual(
        session=session,
        anio=data.anio,
        mes=data.mes,
        user_id=user.id,
        notas=data.notas,
        sucursal_id=target_suc
    )

    from cierres_service import MESES_NOMBRES
    nombre_mes = MESES_NOMBRES[data.mes] if 1 <= data.mes <= 12 else str(data.mes)
    return {
        "status": "ok",
        "message": f"El mes de {nombre_mes} {data.anio} en {suc_nombre} ha sido CERRADO exitosamente.",
        "cierre_id": cierre.id
    }

@app.post("/api/cierres-mes/abrir")
def post_abrir_mes(
    data: AbrirMesSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado. Solo administradores pueden reabrir meses cerrados.")

    if not verify_password(data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Contraseña de administrador incorrecta. Ingrese su contraseña de acceso actual para autorizar la reapertura del periodo."
        )

    target_suc = data.sucursal_id or user.sucursal_id or 1
    suc = session.get(Sucursal, target_suc)
    suc_nombre = suc.nombre.strip() if suc else "Sucursal"

    cierre = abrir_periodo_manual(
        session=session,
        anio=data.anio,
        mes=data.mes,
        user_id=user.id,
        motivo=data.motivo,
        sucursal_id=target_suc
    )

    from cierres_service import MESES_NOMBRES
    nombre_mes = MESES_NOMBRES[data.mes] if 1 <= data.mes <= 12 else str(data.mes)
    return {
        "status": "ok",
        "message": f"El mes de {nombre_mes} {data.anio} en {suc_nombre} ha sido ABIERTO exitosamente para operaciones.",
        "cierre_id": cierre.id
    }

@app.get("/api/cierres-mes/verificar")
def verificar_periodo_cerrado_endpoint(
    fecha: Optional[str] = None,
    sucursal_id: Optional[int] = None,
    session: Session = Depends(get_session)
):
    from cierres_service import parse_fecha
    dt = parse_fecha(fecha)
    cerrado, msg = is_periodo_cerrado(session, dt, sucursal_id=sucursal_id)
    return {
        "cerrado": cerrado,
        "mensaje": msg,
        "fecha": dt.isoformat() if dt else None
    }

# --- USER LIST FOR DROPDOWNS ---
@app.get("/api/usuarios")
def list_usuarios(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """Returns a list of active users to be used in dropdowns (e.g. Responsable de Gasto)"""
    usuarios = session.exec(select(User).where(User.activo == True).order_by(User.username.asc())).all()  # noqa: E712
    # Return minimal data for security
    return [{"id": u.id, "username": u.username} for u in usuarios]

@app.get("/static/calendario.html", response_class=FileResponse)
def serve_calendar(request: Request):
    response = FileResponse("static/calendario.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/static/gastos.html", response_class=FileResponse)
def serve_gastos_html(request: Request):
    response = FileResponse("static/gastos.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/static/ingresos.html", response_class=FileResponse)
def serve_ingresos_html(request: Request):
    response = FileResponse("static/ingresos.html")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

# --- STATIC FILES ---
app.mount("/static", StaticFiles(directory="static"), name="static")


# --- HELPER FUNCTIONS ---
def process_stock_deduction(atencion: Atencion, session: Session, sucursal_id: int):
    """
    Deducts stock based on treatments in the attention.
    Should be called ONLY when validating an attention.
    Now supports Multi-Clinic logic: Deducts from InventarioBodega.
    """
    if not sucursal_id:
        print("WARNING: No sucursal_id provided for stock deduction. Skipping.")
        return

    deductions_made = []
    
    for detalle in atencion.detalles:
        if detalle.tratamiento and detalle.tratamiento.insumos_requeridos:
            # Use the doctor from the detail (or the main doctor of the attention)
            current_doctor_id = detalle.doctor_id if detalle.doctor_id else atencion.doctor_id
            
            for receta in detalle.tratamiento.insumos_requeridos:
                cantidad_a_descontar = receta.cantidad_requerida * detalle.cantidad
                
                # 1. ATTEMPT PRIORITY: Personal Doctor stock (Level 3)
                inv_doctor = None
                if current_doctor_id:
                    inv_doctor = session.exec(select(InventarioDoctor).where(
                        InventarioDoctor.doctor_id == current_doctor_id,
                        InventarioDoctor.insumo_id == receta.insumo_id
                    )).first()

                if inv_doctor:
                    # Deduct from Doctor personal stock, allowing negatives if they used something not recorded
                    inv_doctor.stock_actual -= cantidad_a_descontar
                    session.add(inv_doctor)
                    deductions_made.append(f"{receta.insumo.nombre} (-{cantidad_a_descontar}) @ Doctor {current_doctor_id}")
                else:
                    if current_doctor_id:
                        # Fallback Create negative record if not exists in doctor's maletin
                        new_inv = InventarioDoctor(
                            doctor_id=current_doctor_id,
                            insumo_id=receta.insumo_id,
                            stock_actual=-cantidad_a_descontar
                        )
                        session.add(new_inv)
                        deductions_made.append(f"{receta.insumo.nombre} (CREATED -{cantidad_a_descontar}) @ Doctor {current_doctor_id}")
                    else:
                        print(f"STOCK WARNING: Atencion sin doctor asignado. No se dedujo {receta.insumo.nombre}")
    
    if deductions_made:
        print(f"STOCK UPDATE: Atencion {atencion.id} consumed: {', '.join(deductions_made)}")

# --- API ROUTES ---

@app.get("/api/admin/proxima-ficha")
def get_proxima_ficha(request: Request, session: Session = Depends(get_session)):
    sucursal_id_cookie = request.cookies.get("sucursal_id")
    sucursal_id = int(sucursal_id_cookie) if sucursal_id_cookie else 1
    
    suc = session.get(Sucursal, sucursal_id)
    prefix = suc.nombre[:3].upper().strip() if suc and len(suc.nombre) >= 3 else "GEN"
    
    existing_hcs = session.exec(
        select(Paciente.historia_clinica)
        .where(Paciente.sucursal_id == sucursal_id)
        .where(Paciente.historia_clinica.ilike(f"HC-{prefix}%-%"))
    ).all()
    max_num = 0
    for hc in existing_hcs:
        try:
            num = int(hc.split("-")[-1])
            if num > max_num:
                max_num = num
        except (ValueError, IndexError):
            pass
    new_number = max_num + 1
    
    return {"proxima_ficha": f"HC-{prefix}-{new_number:04d}"}

@app.get("/api/pacientes/buscar-doctor")
def buscar_pacientes_doctor(q: str = "", session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """Búsqueda de pacientes para el doctor: devuelve solo HC, género y edad."""
    if not q or len(q.strip()) < 2:
        return []
    terms = q.strip().split()
    statement = select(Paciente).where(Paciente.sucursal_id == user.sucursal_id)
    for term in terms:
        t = f"%{term}%"
        statement = statement.where(
            (Paciente.nombres.ilike(t)) | (Paciente.apellidos.ilike(t))
        )
    pacientes = session.exec(statement.limit(20)).all()
    return [
        {
            "historia_clinica": p.historia_clinica,
            "nombres": p.nombres,
            "apellidos": p.apellidos,
            "sexo": p.sexo or "—",
            "edad": p.edad,
        }
        for p in pacientes
    ]


@app.get("/api/pacientes")
def search_pacientes(
    q: str = "",
    sucursal_id: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if not q:
        return []
    
    statement = select(Paciente)
    if sucursal_id is not None and sucursal_id.strip() != "":
        s_val = sucursal_id.strip().lower()
        if s_val not in ("all", "0"):
            try:
                target_s_id = int(s_val)
                statement = statement.where(Paciente.sucursal_id == target_s_id)
            except ValueError:
                statement = statement.where(Paciente.sucursal_id == user.sucursal_id)
        # if 'all' or '0', do not filter by sucursal_id
    else:
        statement = statement.where(Paciente.sucursal_id == user.sucursal_id)

    terms = q.strip().split()
    for term in terms:
        t = f"%{term}%"
        statement = statement.where(
            (Paciente.nombres.ilike(t)) |
            (Paciente.apellidos.ilike(t)) |
            (Paciente.numero_identificacion.ilike(t)) |
            (Paciente.historia_clinica.ilike(t))
        )
        
    statement = statement.limit(10)
    pacientes = session.exec(statement).all()
    
    # Calculate financial status for each patient
    results_data = []
    for p in pacientes:
        total_consumido = sum([sum([d.total_calculado for d in a.detalles]) for a in p.atenciones])
        total_pagado = sum([sum([pay.monto for pay in a.pagos]) for a in p.atenciones])
        balance = total_pagado - total_consumido
        
        status = "AL_DIA"
        if balance < -0.01:
            status = "DEUDA"
        elif balance > 0.01:
            status = "FAVOR"
            
        suc_nombre = p.sucursal.nombre if p.sucursal else ""
        doc_nombre = f"Dr. {p.doctor.nombres} {p.doctor.apellidos}".strip() if p.doctor else ""
        results_data.append({
            "id": p.id,
            "nombres": p.nombres,
            "apellidos": p.apellidos,
            "numero_identificacion": p.numero_identificacion,
            "historia_clinica": p.historia_clinica,
            "telefono": p.telefono,
            "email": p.email,
            "sexo": p.sexo,
            "edad": p.edad,
            "ciudad": p.ciudad,
            "sucursal_id": p.sucursal_id,
            "sucursal_nombre": suc_nombre,
            "doctor_id": p.doctor_id,
            "doctor_nombre": doc_nombre,
            "fecha_creacion": p.fecha_creacion,
            "total_pagado": total_pagado,
            "balance": balance,
            "estado_financiero": status,
            "saldo_favor": p.saldo_favor,
            "ortodoncia_activa": bool(p.ortodoncia_activa),
            "ortodoncia_observacion": p.ortodoncia_observacion or ""
        })
        
    return results_data


class PacienteUpdateSchema(BaseModel):
    nombres: str
    apellidos: Optional[str] = ""
    tipo_identificacion: Optional[str] = "CEDULA"
    numero_identificacion: Optional[str] = None
    historia_clinica: Optional[str] = None
    telefono: Optional[str] = ""
    email: Optional[str] = None
    sexo: Optional[str] = None
    edad: Optional[int] = None
    ciudad: Optional[str] = None
    doctor_id: Optional[int] = None
    ortodoncia_activa: Optional[bool] = None
    ortodoncia_observacion: Optional[str] = None

@app.get("/api/pacientes/{paciente_id}")
def get_paciente_detail(paciente_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    doc_nombre = f"Dr. {paciente.doctor.nombres} {paciente.doctor.apellidos}".strip() if paciente.doctor else ""
    return {
        "id": paciente.id,
        "nombres": paciente.nombres,
        "apellidos": paciente.apellidos or "",
        "tipo_identificacion": paciente.tipo_identificacion or "CEDULA",
        "numero_identificacion": paciente.numero_identificacion or "",
        "historia_clinica": paciente.historia_clinica or "",
        "telefono": paciente.telefono or "",
        "email": paciente.email or "",
        "sexo": paciente.sexo or "",
        "edad": paciente.edad,
        "ciudad": paciente.ciudad or "",
        "doctor_id": paciente.doctor_id,
        "doctor_nombre": doc_nombre,
        "saldo_favor": paciente.saldo_favor,
        "ortodoncia_activa": bool(paciente.ortodoncia_activa),
        "ortodoncia_observacion": paciente.ortodoncia_observacion or ""
    }

class PacientePreviewRequest(BaseModel):
    apellidos: str = ""
    nombres: str = ""
    numero_identificacion: str = ""
    edad: Optional[int] = None
    sexo: str = ""
    historia_clinica: str = ""
    sucursal_id: Optional[int] = None

@app.post("/api/pacientes/imprimir-historia-preview")
def print_historia_clinica_preview(data: PacientePreviewRequest, session: Session = Depends(get_session)):
    sucursal = None
    if data.sucursal_id:
        sucursal = session.get(Sucursal, data.sucursal_id)
        
    class MockPaciente:
        pass
        
    paciente_mock = MockPaciente()
    paciente_mock.apellidos = data.apellidos
    paciente_mock.nombres = data.nombres
    paciente_mock.numero_identificacion = data.numero_identificacion
    paciente_mock.edad = data.edad
    paciente_mock.sexo = data.sexo
    paciente_mock.historia_clinica = data.historia_clinica

    try:
        pdf_stream = generar_historia_clinica_pdf(paciente_mock, sucursal)
        headers = {
            'Content-Disposition': 'inline; filename="historia_preview.pdf"'
        }
        return Response(content=pdf_stream.getvalue(), media_type="application/pdf", headers=headers)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/pacientes/{paciente_id}/imprimir-historia")
def print_historia_clinica(paciente_id: int, sucursal_id: Optional[int] = None, session: Session = Depends(get_session)):
    # 1. Obtener el paciente
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
        
    # 2. Obtener la sucursal (para el logo) si se proporciona
    sucursal = None
    if sucursal_id:
        sucursal = session.get(Sucursal, sucursal_id)
        
    # 3. Generar PDF
    try:
        pdf_stream = generar_historia_clinica_pdf(paciente, sucursal)
        # Devolver el archivo PDF para descarga/impresión
        headers = {
            'Content-Disposition': f'inline; filename="historia_{paciente_id}.pdf"'
        }
        return Response(content=pdf_stream.getvalue(), media_type="application/pdf", headers=headers)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error generando PDF: {str(e)}")

@app.put("/api/pacientes/{paciente_id}")
def update_paciente_detail(paciente_id: int, data: PacienteUpdateSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    
    if data.numero_identificacion and data.numero_identificacion.strip():
        new_ced = data.numero_identificacion.strip()
        existing_ced = session.exec(select(Paciente).where(Paciente.numero_identificacion == new_ced).where(Paciente.id != paciente_id)).first()
        if existing_ced:
            raise HTTPException(status_code=400, detail=f"La cédula/ID '{new_ced}' ya está registrada con el paciente {existing_ced.nombres} {existing_ced.apellidos or ''}")
        paciente.numero_identificacion = new_ced

    if data.historia_clinica and data.historia_clinica.strip():
        new_hc = data.historia_clinica.strip()
        existing_hc = session.exec(select(Paciente).where(Paciente.historia_clinica == new_hc).where(Paciente.id != paciente_id)).first()
        if existing_hc:
            raise HTTPException(status_code=400, detail=f"La historia clínica '{new_hc}' ya está asignada a otro paciente")
        paciente.historia_clinica = new_hc

    paciente.nombres = data.nombres.strip()
    paciente.apellidos = (data.apellidos or "").strip()
    if data.tipo_identificacion:
        paciente.tipo_identificacion = data.tipo_identificacion
    paciente.telefono = (data.telefono or "").strip()
    paciente.email = (data.email or "").strip() or None
    paciente.sexo = data.sexo or None
    paciente.edad = data.edad
    paciente.ciudad = (data.ciudad or "").strip() or None
    if data.doctor_id is not None:
        paciente.doctor_id = data.doctor_id or None
    if data.ortodoncia_activa is not None:
        paciente.ortodoncia_activa = bool(data.ortodoncia_activa)
    if data.ortodoncia_observacion is not None:
        paciente.ortodoncia_observacion = data.ortodoncia_observacion.strip() or None

    session.add(paciente)
    session.commit()
    session.refresh(paciente)
    google_contactos.programar_sync(paciente.id)  # crea/actualiza su contacto de Google (en segundo plano)
    doc_nombre = f"Dr. {paciente.doctor.nombres} {paciente.doctor.apellidos}".strip() if paciente.doctor else ""

    return {
        "id": paciente.id,
        "nombres": paciente.nombres,
        "apellidos": paciente.apellidos or "",
        "tipo_identificacion": paciente.tipo_identificacion or "CEDULA",
        "numero_identificacion": paciente.numero_identificacion or "",
        "historia_clinica": paciente.historia_clinica or "",
        "telefono": paciente.telefono or "",
        "email": paciente.email or "",
        "sexo": paciente.sexo or "",
        "edad": paciente.edad,
        "ciudad": paciente.ciudad or "",
        "doctor_id": paciente.doctor_id,
        "doctor_nombre": doc_nombre,
        "saldo_favor": paciente.saldo_favor,
        "ortodoncia_activa": bool(paciente.ortodoncia_activa),
        "ortodoncia_observacion": paciente.ortodoncia_observacion or ""
    }


class PacienteOrtodonciaSchema(BaseModel):
    ortodoncia_activa: bool
    ortodoncia_observacion: Optional[str] = None


@app.put("/api/pacientes/{paciente_id}/ortodoncia")
def update_paciente_ortodoncia(
    paciente_id: int,
    data: PacienteOrtodonciaSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")

    paciente.ortodoncia_activa = bool(data.ortodoncia_activa)
    if data.ortodoncia_observacion is not None:
        paciente.ortodoncia_observacion = data.ortodoncia_observacion.strip() or None

    session.add(paciente)
    session.commit()
    session.refresh(paciente)

    return {
        "id": paciente.id,
        "ortodoncia_activa": bool(paciente.ortodoncia_activa),
        "ortodoncia_observacion": paciente.ortodoncia_observacion or ""
    }









@app.delete("/api/admin/nuke-pacientes")
def nuke_all_pacientes(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role != "admin" or user.username != "admin":
        raise HTTPException(status_code=403, detail="Unicamente el Super-Administrador puede ejecutar esta accion")
    from sqlalchemy import text
    try:
        session.exec(text("DELETE FROM auditoriaatencion"))
        session.exec(text("DELETE FROM historialabono"))
        session.exec(text("DELETE FROM pago"))
        session.exec(text("DELETE FROM atenciondetalle"))
        session.exec(text("DELETE FROM atencion"))
        session.exec(text("DELETE FROM tratamientoencurso"))
        session.exec(text("DELETE FROM gasto"))
        session.exec(text("DELETE FROM paciente"))
        session.commit()
        return {"status": "success", "message": "Base de datos limpia. Se conservaron sucursales, doctores, tratamientos y usuarios."}
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/pacientes/validar-excel")
async def validar_excel_pacientes(file: UploadFile = File(...), user: User = Depends(get_current_user)):
    import openpyxl, io

    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="El archivo debe ser un documento Excel (.xlsx)")

    contents = await file.read()
    wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
    sheet = wb.active

    headers = {str(cell.value).strip(): idx for idx, cell in enumerate(sheet[1]) if cell.value is not None}

    def clean_str(val):
        if val is None:
            return None
        s = str(val).strip()
        return s if s else None

    def get_col(row, col_name):
        if col_name in headers:
            idx = headers[col_name]
            return row[idx] if idx < len(row) else None
        return None

    total = 0
    validas = 0
    sin_nombre = []      # filas sin apellido NI nombre
    nombre_incompleto = []  # filas con solo uno de los dos

    for row_idx, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
        # Skip completely empty rows
        if all(c is None for c in row):
            continue
        total += 1

        apellidos = clean_str(get_col(row, 'APELLIDOS'))
        nombres   = clean_str(get_col(row, 'NOMBRE'))
        cedula    = clean_str(get_col(row, 'CEDULA'))
        ficha     = clean_str(get_col(row, 'FICHA'))

        entry = {
            "fila": row_idx,
            "ficha": ficha or "-",
            "cedula": cedula or "-",
            "apellidos": apellidos or "",
            "nombres": nombres or "",
        }

        if not apellidos and not nombres:
            sin_nombre.append(entry)
        elif not apellidos or not nombres:
            nombre_incompleto.append(entry)
            validas += 1
        else:
            validas += 1

    return {
        "total": total,
        "validas": validas,
        "sin_nombre": len(sin_nombre),
        "nombre_incompleto": len(nombre_incompleto),
        "muestra_sin_nombre": sin_nombre[:20],       # primeras 20 para mostrar en UI
        "muestra_incompleto": nombre_incompleto[:20],
        "columnas_detectadas": list(headers.keys()),
    }


@app.post("/api/pacientes/importar-excel")
async def importar_pacientes_excel(file: UploadFile = File(...), sucursal_id: Optional[int] = Form(None), session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    import openpyxl
    import io
    
    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="El archivo debe ser un documento Excel (.xlsx)")
        
    try:
        contents = await file.read()
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
        sheet = wb.active
        
        # Read the headers from the first row
        headers = {str(cell.value).strip(): idx for idx, cell in enumerate(sheet[1]) if cell.value is not None}
        
        target_sucursal_id = sucursal_id or user.sucursal_id
        suc = session.get(Sucursal, target_sucursal_id)
        prefix = suc.nombre[:3].upper().strip() if suc and len(suc.nombre) >= 3 else "GEN"
        last_patient = session.exec(select(Paciente).order_by(Paciente.id.desc())).first()
        hc_counter = (last_patient.id + 1) if last_patient else 1
        prov_counter = 1
        inserted = 0
        skipped = 0
        
        def clean_str(val):
            if val is None:
                return None
            s = str(val).strip()
            return s if s else None
            
        # Iterate over the rows, skipping the header (row 2 onwards)
        for row in sheet.iter_rows(min_row=2, values_only=True):
            def get_col(col_name):
                if col_name in headers:
                    idx = headers[col_name]
                    if idx < len(row):
                        return row[idx]
                return None

            apellidos = clean_str(get_col('APELLIDOS'))
            nombres = clean_str(get_col('NOMBRE'))
            
            if not apellidos and not nombres:
                skipped += 1
                continue
                
            apellidos = apellidos or ""
            nombres = nombres or ""
            sexo = clean_str(get_col('SEXO'))
            
            edad_val = get_col('EDAD')
            edad = None
            if edad_val is not None:
                try:
                    edad = int(float(edad_val))
                except (ValueError, TypeError):
                    pass
                    
            telefono = clean_str(get_col('TELEFONO'))
            if not telefono:
                telefono = "0999999999"
                
            cedula = clean_str(get_col('CEDULA'))
            if not cedula or len(cedula) < 4:
                cedula = f"PROV-{prov_counter:05d}"
                prov_counter += 1
                
            # Verificar si existe cédula en base de datos
            existing = session.exec(select(Paciente).where(Paciente.numero_identificacion == cedula)).first()
            if existing:
                skipped += 1
                continue
                
            ciudad = clean_str(get_col('CIUDAD'))
            
            ficha_val = clean_str(get_col('FICHA'))
            if ficha_val:
                try:
                    num_ficha = int(float(ficha_val))
                    historia_clinica = f"HC-{prefix}-{num_ficha:04d}"
                except (ValueError, TypeError):
                    # Si tiene letras u otros caracteres raros
                    historia_clinica = f"HC-{prefix}-{ficha_val}"
            else:
                historia_clinica = f"HC-{prefix}-{hc_counter:04d}"
                hc_counter += 1
            
            nuevo_paciente = Paciente(
                tipo_identificacion="CED" if not cedula.startswith("PROV") else "PROV",
                numero_identificacion=cedula,
                nombres=nombres,
                apellidos=apellidos,
                historia_clinica=historia_clinica,
                telefono=telefono,
                email=None,
                sexo=sexo,
                edad=edad,
                ciudad=ciudad,
                activo=True,
                sucursal_id=target_sucursal_id
            )
            session.add(nuevo_paciente)
            inserted += 1
            
        session.commit()
        return {"status": "success", "message": f"¡Éxito! {inserted} pacientes importados masivamente.", "inserted": inserted, "skipped": skipped}
        
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=f"Error procesando archivo: {str(e)}")
@app.get("/api/doctores")
def list_doctores(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """List active doctors, filtered by the user's sucursal (supporting multi-sucursal doctors)."""
    if not user.sucursal_id:
        return []
    query = (
        select(Doctor)
        .outerjoin(DoctorSucursal, Doctor.id == DoctorSucursal.doctor_id)
        .where(Doctor.activo == True)
        .where(
            or_(
                Doctor.sucursal_id == user.sucursal_id,
                Doctor.sucursal_id == None,
                DoctorSucursal.sucursal_id == user.sucursal_id
            )
        )
        .distinct()
    )
    return session.exec(query).all()

@app.get("/api/vendedores")
def list_vendedores(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """Returns non-doctor staff users for the vendedor dropdown (recepcion, admin)."""
    query = select(User).where(User.role != "doctor")
    if user.role != "admin" and user.sucursal_id:
        query = query.where(User.sucursal_id == user.sucursal_id)
    usuarios = session.exec(query).all()
    return [{"id": u.id, "username": u.username} for u in usuarios]

@app.get("/api/tratamientos")
def list_tratamientos(session: Session = Depends(get_session)):
    return session.exec(select(Tratamiento).where(Tratamiento.activo == True)).all()

@app.post("/api/atenciones")
def create_atencion(paciente_id: int, fecha: Optional[str] = None, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    doc_id = user.doctor_id if user.role == "doctor" else None

    fecha_atencion = datetime.now()
    if fecha and user.role == "admin":
        try:
            fecha_atencion = datetime.fromisoformat(fecha)
        except ValueError:
            raise HTTPException(status_code=400, detail="Formato de fecha inválido. Use YYYY-MM-DD o YYYY-MM-DDTHH:MM")

    check_periodo_abierto(session, fecha_atencion, sucursal_id=user.sucursal_id)

    atencion = Atencion(
        paciente_id=paciente_id,
        sucursal_id=user.sucursal_id,
        doctor_id=doc_id,
        fecha=fecha_atencion
    )
    session.add(atencion)
    session.commit()
    session.refresh(atencion)
    return atencion

@app.post("/api/atenciones/{atencion_id}/terminar")
def terminar_atencion_clinica(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Doctor finishes clinical part. Status -> REALIZADO.
    Does NOT deduct stock yet (Reconciliation does that).
    Does NOT process payments.
    """
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")

    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    
    if atencion.validado:
        raise HTTPException(status_code=400, detail="Atención ya validada")

    atencion.estado = "REALIZADO"
    session.add(atencion)
    session.commit()
    return {"status": "ok", "estado": "REALIZADO"}


# ... (omitted get_dashboard_atenciones, get_atencion_detail, add_detalle, delete_detalle, update_detalle, sync_pagos, delete_atencion) ...

@app.post("/api/atenciones/{atencion_id}/validar")
def validar_atencion(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    # Eager load relationships for inventory and payment logic
    atencion = session.exec(
        select(Atencion)
        .where(Atencion.id == atencion_id)
        .options(
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento).selectinload(Tratamiento.insumos_requeridos).selectinload(Receta.insumo),
            selectinload(Atencion.paciente),
            selectinload(Atencion.pagos) # REQUIRED for Wallet deduction
        )
    ).first()
    
    if atencion:
        check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
        if atencion.validado:
             return {"message": "Ya estaba validado"}
             
        atencion.validado = True
        atencion.estado = "FINALIZADO"
        
        # --- INVENTORY DEDUCTION (Multi-Clinic) ---
        # Prefer atencion.sucursal_id (where it was created), fallback to validator's sucursal
        sucursal_target = atencion.sucursal_id if atencion.sucursal_id else user.sucursal_id
        process_stock_deduction(atencion, session, sucursal_target)

        session.add(atencion)
        session.commit()
    return {"message": "Validado con éxito"}

@app.post("/api/atenciones/{atencion_id}/solicitar-revision")
def solicitar_revision_atencion(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Doctor marks attention as needing review from receptionist.
    Status -> POR_REVISAR.
    """
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    
    if atencion.validado:
        raise HTTPException(status_code=400, detail="Atención ya validada")

    atencion.estado = "POR_REVISAR"
    
    # Audit trail
    log = AuditoriaAtencion(
        atencion_id=atencion.id,
        usuario_id=user.id,
        accion="SOLICITAR_REVISION",
        descripcion="El doctor solicitó revisión a recepción"
    )
    session.add(log)
    
    session.add(atencion)
    session.commit()
    return {"message": "Solicitud de revisión enviada a Recepción", "estado": "POR_REVISAR"}


@app.get("/api/atenciones/global")
def get_global_atenciones(
    search: str = None,
    status: str = "all",
    start_date: str = None,
    end_date: str = None,
    page: int = 1,
    size: int = 50,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Returns all attentions with search, payment status, and date range filtering.
    For Pagos Management (Secretary).
    """
    try:
        skip = (page - 1) * size
        query = select(Atencion).order_by(Atencion.fecha.desc()).options(
            selectinload(Atencion.paciente),
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
            selectinload(Atencion.pagos)
        )
        if user.sucursal_id:
            query = query.where(Atencion.sucursal_id == user.sucursal_id)

        # Apply search filter at DB level so pagination doesn't hide results
        if search:
            terms = search.strip().split()
            query = query.join(Paciente, Atencion.paciente_id == Paciente.id)
            for term in terms:
                t = f"%{term}%"
                query = query.where(
                    Paciente.nombres.ilike(t) |
                    Paciente.apellidos.ilike(t) |
                    Paciente.numero_identificacion.ilike(t)
                )

        # Apply Date Filters at DB level for efficiency
        if start_date:
            try:
                start_dt = datetime.strptime(start_date, "%Y-%m-%d")
                query = query.where(Atencion.fecha >= start_dt)
            except ValueError:
                pass
        if end_date:
            try:
                end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
                query = query.where(Atencion.fecha < end_dt)
            except ValueError:
                pass

        # Fetch all matched records from the DB to avoid the pagination-then-filter bug when status is active.
        # Pagination (offset & limit) is applied to the post-filtered list in Python.
        atenciones = session.exec(query).all()

        results = []
        for a in atenciones:
            total_atencion = sum([d.total_calculado for d in a.detalles])
            total_pagado = sum([p.monto for p in a.pagos])
            saldo_pendiente = total_atencion - total_pagado

            # Status Filter
            if status == "pending" and saldo_pendiente <= 0.01:
                continue
            if status == "paid" and saldo_pendiente > 0.01:
                continue

            results.append({
                "id": a.id,
                "fecha": a.fecha,
                "paciente_nombre": f"{a.paciente.nombres} {a.paciente.apellidos}",
                "paciente_id": a.paciente.numero_identificacion,
                "total_atencion": total_atencion,
                "total_pagado": total_pagado,
                "saldo_pendiente": saldo_pendiente,
                "validado": a.validado,
                "estado": a.estado
            })

        # Apply pagination (skip & limit) in Python on the filtered list
        paginated_results = results[skip : skip + size]
        return paginated_results
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/atenciones/dashboard")
def get_dashboard_atenciones(fecha: str = None, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    try:
        today = datetime.now().date()
        today_start = datetime.combine(today, datetime.min.time())

        target_date = datetime.strptime(fecha, "%Y-%m-%d").date() if fecha else today
        target_start = datetime.combine(target_date, datetime.min.time())
        target_end = datetime.combine(target_date, time(23, 59, 59))

        # Auto-validation only when loading today (past days are already conciliated)
        if target_date == today:
            past_unvalidated = session.exec(select(Atencion).where(Atencion.fecha < today_start).where(Atencion.validado == False)).all()
            for att in past_unvalidated:
                att.validado = True
                att.estado = "FINALIZADO"
                target_sucursal = att.sucursal_id if att.sucursal_id else user.sucursal_id
                process_stock_deduction(att, session, target_sucursal)
                session.add(att)
            if past_unvalidated:
                session.commit()

        # Filter Dashboard: Only return attentions from the selected date AND current branch
        query = (
            select(Atencion)
            .where(Atencion.fecha >= target_start)
            .where(Atencion.fecha <= target_end)
            .where(Atencion.sucursal_id == user.sucursal_id) # REQUIRED for Multi-Clinic separation
            .order_by(Atencion.fecha.desc())
            .options(
                selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
                selectinload(Atencion.detalles).selectinload(AtencionDetalle.doctor),
                selectinload(Atencion.paciente),
                selectinload(Atencion.pagos)
            )
        )
        
        if user.role == "doctor" and user.doctor_id:
            # Filter by MAIN doctor OR if they have any treatment in the details
            query = query.join(Atencion.detalles, isouter=True).where(
                (Atencion.doctor_id == user.doctor_id) | 
                (AtencionDetalle.doctor_id == user.doctor_id)
            ).distinct()
            
        atenciones = session.exec(query).all()
        
        results = []
        for a in atenciones:
            if user.role == "doctor" and user.doctor_id:
                detalles_visibles = [
                    d for d in a.detalles
                    if d.doctor_id == user.doctor_id or (d.doctor_id is None and d.vendedor_id is None and a.doctor_id == user.doctor_id)
                ]
                if a.detalles and not detalles_visibles:
                    continue
            else:
                detalles_visibles = list(a.detalles)

            # Aggregate treatments and doctors for the summary row
            tratamientos_names = [d.tratamiento.nombre for d in detalles_visibles if d.tratamiento]
            doctors_names = list(set([d.doctor.nombres + " " + d.doctor.apellidos for d in detalles_visibles if d.doctor]))
            
            # Calculate commission percentages
            comisiones = []
            for d in detalles_visibles:
                if d.porcentaje_comision > 0:
                    comisiones.append(f"{d.porcentaje_comision:.0f}%")
            
            # Calculate payment breakdown
            pagos_map = {"EF": 0, "TR": 0, "TC": 0, "AB": 0}
            for p in a.pagos:
                if p.forma_pago in pagos_map:
                    pagos_map[p.forma_pago] += p.monto

            # Calculate Global Financial Status for the Patient
            try:
                p = a.paciente
                total_consumido = sum([sum([d.total_calculado for d in at.detalles]) for at in p.atenciones])
                total_pagado_global = sum([sum([pay.monto for pay in at.pagos]) for at in p.atenciones])
                patient_balance = total_pagado_global - total_consumido
                
                patient_status = "AL_DIA"
                if patient_balance < -0.01:
                    patient_status = "DEUDA"
                elif patient_balance > 0.01:
                    patient_status = "FAVOR"
            except Exception as e_inner:
                print(f"Error calculating balance for atencion {a.id}: {e_inner}")
                patient_balance = 0
                patient_status = "ERROR"

            total_item = sum(Decimal(str(d.total_calculado)) for d in detalles_visibles) if (user.role == "doctor" and user.doctor_id and detalles_visibles) else a.total_atencion_valor
            
            results.append({
                "id": a.id,
                "fecha": a.fecha, # datetime
                "hora": a.fecha.strftime("%H:%M"),
                "fecha_dia": a.fecha.strftime("%d de %B de %Y"), # Grouping key
                "paciente": {
                    "nombres": a.paciente.nombres,
                    "apellidos": a.paciente.apellidos,
                    "historia_clinica": a.paciente.historia_clinica
                },
                "resumen_tratamientos": ", ".join(tratamientos_names) if tratamientos_names else "-",
                "resumen_doctores": ", ".join(doctors_names) if doctors_names else "-",
                "resumen_comisiones": ", ".join(comisiones) if comisiones else "-",
                "total": total_item,
                "pagos": pagos_map,
                "pagado": sum(pagos_map.values()),
                "saldo_pendiente": a.total_atencion_valor - sum(pagos_map.values()), # Re-calc locally
                "validado": a.validado,
                "estado": a.estado,
                "patient_balance": patient_balance,
                "patient_financial_status": patient_status,
                "observaciones": a.observaciones or "",
                "detalles": [
                    {
                        "id": d.id,
                        "tratamiento_nombre": d.tratamiento.nombre if d.tratamiento else "-",
                        "doctor_nombre": (d.doctor.nombres + " " + d.doctor.apellidos) if d.doctor else "-",
                        "porcentaje_comision": float(d.porcentaje_comision),
                        "precio_unitario": float(d.precio_unitario),
                        "cantidad": d.cantidad,
                        "total": float(d.total_calculado)
                    }
                    for d in detalles_visibles
                ]
            })
        return results
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
@app.get("/api/atenciones/historial")
def get_historial_atenciones(
    q: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    tratamiento_id: Optional[int] = None,
    page: int = 1,
    size: int = 500,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    try:
        skip = (page - 1) * size
        query = (
            select(Atencion)
            .where(Atencion.sucursal_id == user.sucursal_id)
            .options(
                selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
                selectinload(Atencion.detalles).selectinload(AtencionDetalle.doctor),
                selectinload(Atencion.paciente),
                selectinload(Atencion.pagos)
            )
        )

        # 1. Filter by Doctor if applicable (only conciliated/validated attentions count in history & payroll)
        if user.role == "doctor" and user.doctor_id:
            query = query.where(Atencion.validado == True).join(Atencion.detalles, isouter=True).where(
                (Atencion.doctor_id == user.doctor_id) |
                (AtencionDetalle.doctor_id == user.doctor_id)
            ).distinct()

        # 2. Search by Patient Name
        if q:
            query = query.join(Atencion.paciente).where(
                (Paciente.nombres.contains(q)) | (Paciente.apellidos.contains(q))
            )

        # 3. Date range filter
        if start_date:
            query = query.where(Atencion.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
        if end_date:
            query = query.where(Atencion.fecha < datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1))

        # 4. Treatment filter (subquery to avoid join conflicts)
        if tratamiento_id:
            query = query.where(
                Atencion.id.in_(
                    select(AtencionDetalle.atencion_id).where(AtencionDetalle.tratamiento_id == tratamiento_id)
                )
            )
            
        # 5. Execution (With Pagination)
        atenciones = session.exec(query.order_by(Atencion.fecha.desc()).offset(skip).limit(size)).all()

        # Calculate FIFO cascade for all involved patients so commissions match /api/nomina/pendientes 100%
        pacientes_ids = {a.paciente_id for a in atenciones if a.paciente_id}
        cascada_items = calcular_cascada_paciente(
            session=session,
            pacientes_ids=pacientes_ids,
            sucursal_id=user.sucursal_id,
            include_paid=True
        )
        cascada_by_detalle = {r["detalle"].id: r for r in cascada_items}
        
        results = []
        for a in atenciones:
            if user.role == "doctor" and user.doctor_id:
                detalles_visibles = [
                    d for d in a.detalles
                    if d.doctor_id == user.doctor_id or (d.doctor_id is None and d.vendedor_id is None and a.doctor_id == user.doctor_id)
                ]
            else:
                detalles_visibles = list(a.detalles)

            if tratamiento_id:
                detalles_visibles = [d for d in detalles_visibles if d.tratamiento_id == tratamiento_id]

            if a.detalles and not detalles_visibles:
                continue

            tratamientos_names = [d.tratamiento.nombre for d in detalles_visibles if d.tratamiento]
            doctors_names = list(set([d.doctor.nombres + " " + d.doctor.apellidos for d in detalles_visibles if d.doctor]))
            
            comisiones = []
            for d in detalles_visibles:
                if d.porcentaje_comision > 0:
                    comisiones.append(f"{d.porcentaje_comision:.0f}%")
            
            pagos_map = {"EF": 0, "TR": 0, "TC": 0, "AB": 0}
            for p in a.pagos:
                if p.forma_pago in pagos_map:
                    pagos_map[p.forma_pago] += p.monto

            # Patient status
            patient_balance = 0.0
            patient_status = "AL_DIA"
            if a.paciente:
                # Use saldo_favor as the base for the patient's balance status
                patient_balance = float(a.paciente.saldo_favor)
                if patient_balance < -0.01:
                    patient_status = "DEUDA"
                elif patient_balance > 0.01:
                    patient_status = "FAVOR"

            if (user.role == "doctor" and user.doctor_id) or tratamiento_id:
                total_item = float(sum(float(d.total_calculado) for d in detalles_visibles)) if detalles_visibles else float(a.total_atencion_valor)
            else:
                total_item = float(a.total_atencion_valor)

            detalles_serializados = []
            for d in detalles_visibles:
                cas = cascada_by_detalle.get(d.id)
                if cas is not None:
                    com_val = round(float(cas["comision_real_total"]), 2)
                    com_pag = round(float(cas["comision_ya_pagada"]), 2)
                    com_pen = round(float(cas["comision_pendiente"]), 2)
                else:
                    com_teo = float(d.total_calculado) * (float(d.porcentaje_comision) / 100.0)
                    raw_pag = float(d.comision_pagada_monto or 0.0)
                    com_pag = round(com_teo if (raw_pag <= 0.0 and d.comision_pagada) else raw_pag, 2)
                    com_val = round(com_teo, 2)
                    com_pen = round(max(com_val - com_pag, 0.0), 2)

                detalles_serializados.append({
                    "id": d.id,
                    "tratamiento_nombre": d.tratamiento.nombre if d.tratamiento else "-",
                    "doctor_nombre": (d.doctor.nombres + " " + d.doctor.apellidos) if d.doctor else "-",
                    "porcentaje_comision": float(d.porcentaje_comision),
                    "precio_unitario": float(d.precio_unitario),
                    "cantidad": d.cantidad,
                    "total": float(d.total_calculado),
                    "comision_valor": com_val,
                    "comision_pagada": com_pag,
                    "comision_pendiente": com_pen
                })
            
            results.append({
                "id": a.id,
                "fecha": a.fecha,
                "hora": a.fecha.strftime("%H:%M"),
                "fecha_dia": a.fecha.strftime("%d de %B de %Y"),
                "paciente": {
                    "nombres": a.paciente.nombres if a.paciente else "N/A",
                    "apellidos": a.paciente.apellidos if a.paciente else "",
                    "historia_clinica": a.paciente.historia_clinica if a.paciente else ""
                },
                "resumen_tratamientos": ", ".join(tratamientos_names) if tratamientos_names else "-",
                "resumen_doctores": ", ".join(doctors_names) if doctors_names else "-",
                "resumen_comisiones": ", ".join(comisiones) if comisiones else "-",
                "total": total_item,
                "pagos": pagos_map,
                "pagado": sum(pagos_map.values()),
                "saldo_pendiente": float(a.total_atencion_valor - sum(pagos_map.values())),
                "validado": a.validado,
                "estado": a.estado,
                "patient_balance": patient_balance,
                "patient_financial_status": patient_status,
                "detalles": detalles_serializados
            })
        return results

    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/atenciones/{atencion_id}")
def get_atencion_detail(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    # Use eager loading to avoid lazy-load issues in serialization
    atencion = session.exec(
        select(Atencion)
        .where(Atencion.id == atencion_id)
        .options(
            selectinload(Atencion.paciente),
            selectinload(Atencion.pagos),
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.doctor)
        )
    ).first()

    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    
    # Calculate Global Financial Status for the Patient
    p = atencion.paciente
    total_consumido_global = sum([sum([d.total_calculado for d in at.detalles]) for at in p.atenciones])
    total_pagado_global = sum([sum([pay.monto for pay in at.pagos]) for at in p.atenciones])
    patient_balance = total_pagado_global - total_consumido_global
    
    patient_status = "AL_DIA"
    if patient_balance < -0.01:
        patient_status = "DEUDA"
    elif patient_balance > 0.01:
        patient_status = "FAVOR"

    # Custom serialization ensuring clean data and unified property names
    return {
        "id": atencion.id,
        "fecha": atencion.fecha,
        "estado": atencion.estado,
        "validado": atencion.validado,
        "observaciones": atencion.observaciones,
        # Unified total names for FE consistency
        "total_atencion": atencion.total_atencion_valor,
        "total_pagado": atencion.total_pagado,
        "saldo_pendiente": atencion.saldo_pendiente,
        "paciente": {
            "id": atencion.paciente.id,
            "nombres": atencion.paciente.nombres,
            "apellidos": atencion.paciente.apellidos,
            "numero_identificacion": atencion.paciente.numero_identificacion,
            "historia_clinica": atencion.paciente.historia_clinica,
            "balance": patient_balance,
            "saldo_favor": atencion.paciente.saldo_favor,
            "financial_status": patient_status
        },
        "detalles": [
            {
                "id": d.id,
                "tratamiento_id": d.tratamiento_id,
                "doctor_id": d.doctor_id,
                "vendedor_id": d.vendedor_id,
                "tratamiento_nombre": d.tratamiento.nombre if d.tratamiento else "Desconocido",
                "get_doctor": (
                    f"Dr. {d.doctor.nombres} {d.doctor.apellidos}" if d.doctor
                    else (f"Venta: {d.vendedor.username}" if d.vendedor else "Recepción")
                ),
                "doctor_nombre": f"{d.doctor.nombres} {d.doctor.apellidos}" if d.doctor else None,
                "vendedor_nombre": d.vendedor.username if d.vendedor else None,
                "nombre_tratamiento": d.tratamiento.nombre if d.tratamiento else "Desconocido",
                "precio_unitario": d.precio_unitario,
                "cantidad": d.cantidad,
                "porcentaje_comision": d.porcentaje_comision,
                "total": d.total_calculado
            } for d in atencion.detalles
        ],
        "pagos": [
            {
                "id": p.id,
                "fecha": p.fecha,
                "forma_pago": p.forma_pago,
                "monto": p.monto
            } for p in atencion.pagos
        ],
        "totales": {
            "total_atencion": atencion.total_atencion_valor,
            "total_pagado": atencion.total_pagado,
            "saldo_pendiente": atencion.saldo_pendiente
        }
    }

@app.post("/api/atenciones/{atencion_id}/detalles")
def add_detalle(
    atencion_id: int,
    tratamiento_id: int,
    precio: float,
    cantidad: int = 1,
    doctor_id: Optional[int] = None,
    vendedor_id: Optional[int] = None,
    comision: float = 0,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    if atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede modificar una atención validada")
    check_recepcion_time_limit(atencion, user)

    detalle = AtencionDetalle(
        atencion_id=atencion_id,
        tratamiento_id=tratamiento_id,
        precio_unitario=precio,
        cantidad=max(1, int(cantidad)),
        porcentaje_comision=comision,
        doctor_id=doctor_id,
        vendedor_id=vendedor_id
    )
    session.add(detalle)
    
    # Marcar automáticamente paciente como ortodoncia activa si corresponde
    trat = session.get(Tratamiento, tratamiento_id)
    if trat and (trat.codigo or "").strip().upper() in ("INSTAL", "CNTRL", "INSAUTLIG", "INSAUTLIGA", "CATLIG"):
        pac = session.get(Paciente, atencion.paciente_id)
        if pac and not pac.ortodoncia_activa:
            pac.ortodoncia_activa = True
            session.add(pac)

    # LOG
    t_nombre = trat.nombre if trat else "Tratamiento"
    registrar_log(atencion_id, "Tratamiento Añadido", f"Se agregó '{t_nombre}' por ${precio}", session, user)
    
    session.commit()
    return {"message": "Detalle agregado"}

@app.delete("/api/detalles/{detalle_id}")
def delete_detalle(
    detalle_id: int,
    accion: str = "dejar_abono",
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="No tienes permiso para eliminar tratamientos")
    detalle = session.get(AtencionDetalle, detalle_id)
    if not detalle:
        return {"message": "Detalle no encontrado"}

    atencion = session.get(Atencion, detalle.atencion_id)
    if atencion:
        check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    if atencion and atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede modificar una atención validada")
    if atencion:
        check_recepcion_time_limit(atencion, user)

    monto_detalle = detalle.total_calculado
    nuevo_total = atencion.total_atencion_valor - monto_detalle
    exceso = atencion.total_pagado - nuevo_total

    if exceso > 0:
        if accion == "eliminar_pago":
            pagos = sorted(atencion.pagos, key=lambda p: p.fecha, reverse=True)
            por_reducir = Decimal(str(exceso))
            for pago in pagos:
                if por_reducir <= 0:
                    break
                if pago.monto <= por_reducir:
                    por_reducir -= pago.monto
                    session.delete(pago)
                else:
                    pago.monto -= por_reducir
                    por_reducir = Decimal("0")
                    session.add(pago)
        else:  # dejar_abono
            paciente = session.get(Paciente, atencion.paciente_id)
            if paciente:
                paciente.saldo_favor += Decimal(str(exceso))
                session.add(paciente)
                abono = HistorialAbono(
                    paciente_id=paciente.id,
                    usuario_id=user.id,
                    monto=Decimal(str(exceso)),
                    metodo_pago="ABONO",
                    concepto="Saldo a favor por tratamiento eliminado"
                )
                session.add(abono)

    registrar_log(detalle.atencion_id, "Tratamiento Eliminado", f"Se eliminó '{detalle.tratamiento.nombre}'", session)
    session.delete(detalle)
    session.commit()
    return {"message": "Detalle eliminado"}

from pydantic import BaseModel

class UpdateDetail(BaseModel):
    tratamiento_id: int
    doctor_id: Optional[int] = None
    vendedor_id: Optional[int] = None
    cantidad: int = 1
    precio: float
    comision: float

@app.put("/api/detalles/{detalle_id}")
def update_detalle(detalle_id: int, data: UpdateDetail, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    detalle = session.get(AtencionDetalle, detalle_id)
    if not detalle:
        raise HTTPException(status_code=404, detail="Detalle no encontrado")

    atencion = session.get(Atencion, detalle.atencion_id)
    if atencion:
        check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    if atencion and atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede modificar una atención validada")
    if atencion:
        check_recepcion_time_limit(atencion, user)

    # Snapshot previo para la auditoría
    antes = {
        "tratamiento": detalle.tratamiento.nombre if detalle.tratamiento else str(detalle.tratamiento_id),
        "tratamiento_id": detalle.tratamiento_id,
        "cantidad": detalle.cantidad,
        "doctor_id": detalle.doctor_id,
        "precio": Decimal(str(detalle.precio_unitario or 0)),
        "comision": Decimal(str(detalle.porcentaje_comision or 0)),
    }

    detalle.tratamiento_id = data.tratamiento_id
    detalle.cantidad = max(1, int(data.cantidad))
    detalle.doctor_id = data.doctor_id

    # If the user sets a doctor, wipe the vendedor_id.
    # Otherwise, preserve the existing vendedor_id.
    if data.doctor_id:
         detalle.vendedor_id = None
    elif data.vendedor_id is not None:
         detalle.vendedor_id = data.vendedor_id

    detalle.precio_unitario = data.precio
    detalle.porcentaje_comision = data.comision

    # --- Auditoría de cambios ---
    cambios = []
    if antes["tratamiento_id"] != detalle.tratamiento_id:
        nuevo_trat = session.get(Tratamiento, detalle.tratamiento_id)
        cambios.append(f"tratamiento '{antes['tratamiento']}' → '{nuevo_trat.nombre if nuevo_trat else detalle.tratamiento_id}'")
    nuevo_precio = Decimal(str(data.precio))
    if antes["precio"] != nuevo_precio:
        cambios.append(f"precio ${antes['precio']:.2f} → ${nuevo_precio:.2f}")
    if antes["cantidad"] != detalle.cantidad:
        cambios.append(f"cantidad {antes['cantidad']} → {detalle.cantidad}")
    if antes["doctor_id"] != detalle.doctor_id:
        cambios.append(f"doctor {antes['doctor_id'] or 'recepción'} → {detalle.doctor_id or 'recepción'}")
    nueva_comision = Decimal(str(data.comision))
    if antes["comision"] != nueva_comision:
        cambios.append(f"comisión {antes['comision']:.2f}% → {nueva_comision:.2f}%")
    if cambios:
        registrar_log(
            detalle.atencion_id,
            "Tratamiento Modificado",
            f"'{antes['tratamiento']}': " + ", ".join(cambios),
            session,
            user,
        )

    session.add(detalle)
    session.commit()
    return {"message": "Detalle actualizado"}

class UpdateAtencion(BaseModel):
    observaciones: str | None = None

@app.put("/api/atenciones/{atencion_id}/fecha")
def update_atencion_fecha(atencion_id: int, fecha: str, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador puede cambiar la fecha de una atención")
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    try:
        nueva_fecha_dt = datetime.fromisoformat(fecha)
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Use YYYY-MM-DD")
    check_periodo_abierto(session, nueva_fecha_dt, sucursal_id=atencion.sucursal_id)
    atencion.fecha = nueva_fecha_dt
    registrar_log(atencion_id, "Fecha Modificada", f"Fecha cambiada a {fecha}", session, user)
    session.add(atencion)
    session.commit()
    return {"message": "Fecha actualizada"}

@app.put("/api/atenciones/{atencion_id}")
def update_atencion(atencion_id: int, data: UpdateAtencion, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
        
    if atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede modificar una atención validada")

    if data.observaciones is not None:
        anterior = (atencion.observaciones or "").strip()
        nueva = (data.observaciones or "").strip()
        if anterior != nueva:
            def _recortar(t, n=500):
                return t if len(t) <= n else t[:n] + "…"
            atencion.observaciones = data.observaciones
            registrar_log(
                atencion_id,
                "Notas Actualizadas",
                f"Antes: «{_recortar(anterior) or '(vacío)'}» → Ahora: «{_recortar(nueva) or '(vacío)'}»",
                session,
                user,
            )
    
    session.add(atencion)
    session.commit()
    return {"message": "Atención actualizada"}

from pydantic import BaseModel
class PaymentSync(BaseModel):
    efectivo: float
    transferencia: float
    tarjeta: float
    abono: float
    metodo_excedente: Optional[str] = None
    concepto_excedente: Optional[str] = None
    confirmar_abono: bool = False

@app.post("/api/atenciones/{atencion_id}/pagos/sync")
def sync_pagos(atencion_id: int, data: PaymentSync, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    if atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede modificar una atención validada")

    pago_directo = Decimal(str(data.efectivo)) + Decimal(str(data.transferencia)) + Decimal(str(data.tarjeta))
    if pago_directo > 0 and len(atencion.detalles) == 0 and not data.confirmar_abono:
        raise HTTPException(
            status_code=409,
            detail={"code": "SIN_TRATAMIENTOS", "monto": float(pago_directo)}
        )

    # --- WALLET ADJUSTMENT (Inmediata) ---
    # Calculamos la diferencia entre el abono anterior y el nuevo
    old_abono = Decimal(sum([p.monto for p in atencion.pagos if p.forma_pago == "AB"]))
    # Usar str() para evitar problemas de precisión de float a Decimal
    new_abono = Decimal(str(data.abono)) 
    diff = new_abono - old_abono

    if diff != 0:
        if diff > 0 and atencion.paciente.saldo_favor < diff:
             raise HTTPException(status_code=400, detail=f"Saldo insuficiente en billetera. Disponible: ${atencion.paciente.saldo_favor}, Requerido adicional: ${diff}")
        
        atencion.paciente.saldo_favor -= diff
        session.add(atencion.paciente)
        registrar_log(atencion_id, "Billetera Ajustada", f"Uso de billetera cambiado de ${old_abono} a ${new_abono}", session, user)

    # --- OVERPAYMENT LOGIC (Automatic Recharge) ---
    new_efectivo = Decimal(str(data.efectivo))
    new_transferencia = Decimal(str(data.transferencia))
    new_tarjeta = Decimal(str(data.tarjeta))

    total_received = new_efectivo + new_transferencia + new_tarjeta + new_abono
    total_due = atencion.total_atencion_valor

    # Revert any previous auto-surplus for this atencion before recalculating
    prev_historial = session.exec(
        select(HistorialAbono)
        .where(HistorialAbono.atencion_id == atencion_id)
    ).all()
    for ph in prev_historial:
        atencion.paciente.saldo_favor -= ph.monto
        session.delete(ph)
    session.add(atencion.paciente)

    if total_received > total_due:
        surplus = total_received - total_due

        # 1. Credit surplus to Wallet
        atencion.paciente.saldo_favor += surplus
        session.add(atencion.paciente)

        metodo_final = data.metodo_excedente if data.metodo_excedente else "Desconocido"
        historial = HistorialAbono(
            paciente_id=atencion.paciente.id,
            usuario_id=user.id if user else None,
            atencion_id=atencion_id,
            monto=surplus,
            metodo_pago=metodo_final,
            concepto=data.concepto_excedente or f"Excedente de pago en Atención #{atencion_id}",
            fecha=atencion.fecha,
        )
        session.add(historial)

        registrar_log(atencion_id, "Recarga Automática", f"Sobrepago de ${surplus} acreditado a Billetera", session, user)

        # 2. Adjust payments to not exceed total_due for accounting purposes
        remaining_reduction = surplus
        
        # Helper to safely reduce a money metric and the remaining reduction
        def reduce_amount(current_amount, target_reduction):
             deduct = min(current_amount, target_reduction)
             return current_amount - deduct, target_reduction - deduct

        # Prioritize deducting from the method the user explicitly declared as the surplus source
        if metodo_final == "Efectivo" and remaining_reduction > 0 and new_efectivo > 0:
             new_efectivo, remaining_reduction = reduce_amount(new_efectivo, remaining_reduction)
             
        if metodo_final == "Transferencia" and remaining_reduction > 0 and new_transferencia > 0:
             new_transferencia, remaining_reduction = reduce_amount(new_transferencia, remaining_reduction)
             
        if metodo_final == "Tarjeta" and remaining_reduction > 0 and new_tarjeta > 0:
             new_tarjeta, remaining_reduction = reduce_amount(new_tarjeta, remaining_reduction)
             
        # If there is STILL remaining reduction (e.g. they typed TR: 10, EF: 120 and chose TR as source),
        # fallback to waterfall reduction to guarantee exact total_due matches.
        if remaining_reduction > 0 and new_efectivo > 0:
             new_efectivo, remaining_reduction = reduce_amount(new_efectivo, remaining_reduction)
             
        if remaining_reduction > 0 and new_transferencia > 0:
             new_transferencia, remaining_reduction = reduce_amount(new_transferencia, remaining_reduction)
             
        if remaining_reduction > 0 and new_tarjeta > 0:
             new_tarjeta, remaining_reduction = reduce_amount(new_tarjeta, remaining_reduction)

    # Informative log about final payments (adjusted)
    registrar_log(atencion_id, "Pagos Sincronizados", f"Finales - Ef: ${new_efectivo}, Tr: ${new_transferencia}, Tc: ${new_tarjeta}", session, user)

    # Wipe existing payments
    for p in atencion.pagos:
        session.delete(p)
    
    # Add new payments (using adjusted values)
    pago_fecha = atencion.fecha
    if new_efectivo > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="EF", monto=new_efectivo, fecha=pago_fecha))
    if new_transferencia > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="TR", monto=new_transferencia, fecha=pago_fecha))
    if new_tarjeta > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="TC", monto=new_tarjeta, fecha=pago_fecha))
    if new_abono > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="AB", monto=new_abono, fecha=pago_fecha))

    session.commit()
    return {"message": "Pagos actualizados"}

@app.put("/api/atenciones/{atencion_id}/pagos")
def update_atencion_pagos(atencion_id: int, data: dict, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Specifically for Secretary to adjust payments after attention is finished.
    Expects data: {"efectivo": X, "transferencia": Y, "tarjeta": Z, "abono": W}
    """
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    
    # Validation: Only secretary/admin can use this specific post-closure edit
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos para editar pagos")

    # --- WALLET ADJUSTMENT (Inmediata) ---
    old_abono = sum([p.monto for p in atencion.pagos if p.forma_pago == "AB"])
    new_abono = Decimal(data.get("abono", 0))
    diff = new_abono - Decimal(old_abono)

    if diff != 0:
        if diff > 0 and atencion.paciente.saldo_favor < diff:
             raise HTTPException(status_code=400, detail=f"Saldo insuficiente en billetera.")
        
        atencion.paciente.saldo_favor -= diff
        session.add(atencion.paciente)
        registrar_log(atencion_id, "Billetera Ajustada (Manual)", f"Abono cambiado de ${old_abono} a ${new_abono}", session, user)

    # --- OVERPAYMENT LOGIC (Automatic Recharge) ---
    new_efectivo = Decimal(data.get("efectivo", 0))
    new_transferencia = Decimal(data.get("transferencia", 0))
    new_tarjeta = Decimal(data.get("tarjeta", 0))
    
    total_received = new_efectivo + new_transferencia + new_tarjeta + new_abono
    total_due = atencion.total_atencion_valor

    if total_received > total_due:
        surplus = total_received - total_due
        
        # 1. Credit surplus to Wallet
        atencion.paciente.saldo_favor += surplus
        session.add(atencion.paciente)
        registrar_log(atencion_id, "Recarga Automática", f"Sobrepago de ${surplus} acreditado a Billetera", session, user)

        # 2. Adjust payments to not exceed total_due for accounting purposes
        # Strategy: Reduce from Cash first, then Transfer, then Card
        remaining_reduction = surplus
        
        if remaining_reduction > 0 and new_efectivo > 0:
            deduct = min(new_efectivo, remaining_reduction)
            new_efectivo -= deduct
            remaining_reduction -= deduct
            
        if remaining_reduction > 0 and new_transferencia > 0:
            deduct = min(new_transferencia, remaining_reduction)
            new_transferencia -= deduct
            remaining_reduction -= deduct
            
        if remaining_reduction > 0 and new_tarjeta > 0:
            deduct = min(new_tarjeta, remaining_reduction)
            new_tarjeta -= deduct
            remaining_reduction -= deduct

    # Informative log
    registrar_log(atencion_id, "Pagos Editados (Manual)", f"Nuevos montos - Ef: {new_efectivo}, Tr: {new_transferencia}, Tc: {new_tarjeta}", session, user)

    # Wipe old payments for this attention
    for p in atencion.pagos:
        session.delete(p)
    session.flush() # Ensure deletions are processed before adding new ones
    
    # Add new payments (use adjusted values)
    pago_fecha = atencion.fecha
    if new_efectivo > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="EF", monto=new_efectivo, fecha=pago_fecha))
    if new_transferencia > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="TR", monto=new_transferencia, fecha=pago_fecha))
    if new_tarjeta > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="TC", monto=new_tarjeta, fecha=pago_fecha))
    if new_abono > 0:
        session.add(Pago(atencion_id=atencion_id, forma_pago="AB", monto=new_abono, fecha=pago_fecha))

    session.commit()
    return {"message": "Pagos actualizados correctamente"}


@app.post("/api/atenciones/{atencion_id}/pagos/add")
def add_atencion_pago(atencion_id: int, data: dict, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Transactional Add Payment (Abono de CxC).
    Expects data: {"forma_pago": "EF"|"TR"|"TC"|"AB", "monto": 10.00}
    """
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    
    # Validar que el período actual (hoy) esté abierto para registrar el nuevo cobro
    now = datetime.now()
    check_periodo_abierto(session, now, sucursal_id=atencion.sucursal_id)
    
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos para agregar pagos")

    forma_pago = data.get("forma_pago")
    if forma_pago not in ["EF", "TR", "TC", "AB"]:
        raise HTTPException(status_code=400, detail="Forma de pago inválida")

    try:
        monto = Decimal(data.get("monto", 0))
    except:
         raise HTTPException(status_code=400, detail="Monto inválido")
         
    if monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser positivo")

    # --- ABONO LOGIC (Wallet Deduction) ---
    if forma_pago == "AB":
        if atencion.paciente.saldo_favor < monto:
             raise HTTPException(status_code=400, detail=f"Saldo insuficiente en billetera (${atencion.paciente.saldo_favor})")
        
        # Deduct from wallet immediately
        atencion.paciente.saldo_favor -= monto
        session.add(atencion.paciente)
        registrar_log(atencion_id, "Pago con Billetera", f"Se descontaron ${monto} de la billetera", session, user)

    # --- REGULAR PAYMENTS & SURPLUS LOGIC ---
    else:
        # Check for overpayment against the TOTAL DUE vs (TOTAL PAID + CURRENT AMT)
        total_due = atencion.total_atencion_valor
        total_paid = atencion.total_pagado # Logic in model sums existing payments
        
        if total_paid + monto > total_due:
            surplus = (total_paid + monto) - total_due
            
            # If the surplus is the ENTIRE amount (already paid in full), credit all to wallet
            # If partial, credit only the excess
            
            credit_to_wallet = surplus
            payment_record = monto - surplus # This ensures the attention balances exactly to 0 pending
            
            if credit_to_wallet > 0:
                atencion.paciente.saldo_favor += credit_to_wallet
                session.add(atencion.paciente)

                # NEW: Record the overpayment as a proper Wallet Recharge in HistorialAbono
                metodo_excedente = data.get("metodo_excedente", forma_pago)
                
                historial = HistorialAbono(
                    paciente_id=atencion.paciente.id,
                    usuario_id=user.id if user else None,
                    atencion_id=atencion_id,
                    monto=Decimal(credit_to_wallet),
                    metodo_pago=metodo_excedente,
                    concepto=f"Excedente de pago en Atención #{atencion_id}",
                    fecha=atencion.fecha,
                )
                session.add(historial)

                registrar_log(atencion_id, "Sobrepago a Billetera", f"Excedente de ${credit_to_wallet} acreditado a billetera", session, user)
            
            # If there is a remaining valid payment part, update 'monto' to that
            # BUT: Transactions normally record the actual event. 
            # If I hand you $100 bill for a $50 debt. You record "Paid $50, changed $50".
            # The system wants to record payments attached to the attention. 
            # If we record $100 payment, the balance becomes -$50.
            # To strictly balance the attention, we record $50 payment. 
            
            monto = payment_record 
            
            if monto <= 0 and credit_to_wallet > 0:
                 # Fully covered by overpayment logic (e.g. debt was 0)
                 # We just return success as we moved money to wallet
                 session.commit()
                 return {"message": "Monto acreditado totalmente a billetera"}

    # Record the payment con fecha actual (momento del cobro del abono)
    if monto > 0:
        pago = Pago(atencion_id=atencion_id, forma_pago=forma_pago, monto=monto, fecha=now)
        session.add(pago)
        registrar_log(atencion_id, "Pago Agregado", f"Pago de ${monto} vía {forma_pago}", session, user)
    
    session.commit()
    return {"message": "Pago registrado correctamente", "pagos": atencion.pagos}

@app.delete("/api/atenciones/{atencion_id}")
def delete_atencion(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Solo admin o recepción pueden eliminar atenciones")
    atencion = session.get(Atencion, atencion_id)
    if not atencion:
        raise HTTPException(status_code=404, detail="Atención no encontrada")
    check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
    if atencion.validado and user.role != "admin":
        raise HTTPException(status_code=400, detail="No se puede eliminar una atención validada")
    check_recepcion_time_limit(atencion, user)

    paciente = session.exec(
        select(Paciente)
        .where(Paciente.id == atencion.paciente_id)
    ).first()

    if paciente:
        # 1. Revertir sobrepagos que se acreditaron a la billetera desde esta atencion
        historial_atencion = session.exec(
            select(HistorialAbono).where(HistorialAbono.atencion_id == atencion_id)
        ).all()
        for h in historial_atencion:
            paciente.saldo_favor -= h.monto
            session.delete(h)

        # 2. Devolver montos pagados con billetera (AB) al saldo del paciente
        total_abono = sum([p.monto for p in atencion.pagos if p.forma_pago == "AB"])
        if total_abono > 0:
            paciente.saldo_favor += total_abono

        session.add(paciente)

    session.delete(atencion)
    session.commit()
    return {"message": "Atención eliminada"}

@app.get("/api/pagos/bonos")
def get_bonos_report(
    start_date: str = None, 
    end_date: str = None, 
    search: str = None, 
    page: int = 1,
    size: int = 50,
    session: Session = Depends(get_session), 
    user: User = Depends(get_current_user)
):
    # Basic security check
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos para ver reportes de pagos")

    target_sucursal = user.sucursal_id

    # 1. Recargas (Ingresos a Billetera: tanto directas como registradas en atención)
    q_recargas = (
        select(HistorialAbono)
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
    )
    if target_sucursal:
        q_recargas = q_recargas.where(Paciente.sucursal_id == target_sucursal)

    if search:
        search_val = f"%{search}%"
        q_recargas = q_recargas.where(
            (Paciente.nombres.ilike(search_val)) | 
            (Paciente.apellidos.ilike(search_val)) | 
            (Paciente.numero_identificacion.ilike(search_val))
        )

    if start_date:
        q_recargas = q_recargas.where(HistorialAbono.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        q_recargas = q_recargas.where(HistorialAbono.fecha < end_dt)

    recargas = session.exec(q_recargas).all()

    # 2. Consumos en Citas (Egresos de Billetera: forma_pago == 'AB')
    q_consumos = (
        select(Pago)
        .join(Atencion, Pago.atencion_id == Atencion.id)
        .join(Paciente, Atencion.paciente_id == Paciente.id)
        .where(func.upper(Pago.forma_pago) == "AB")
    )
    if target_sucursal:
        q_consumos = q_consumos.where(Atencion.sucursal_id == target_sucursal)

    if search:
        search_val = f"%{search}%"
        q_consumos = q_consumos.where(
            (Paciente.nombres.ilike(search_val)) | 
            (Paciente.apellidos.ilike(search_val)) | 
            (Paciente.numero_identificacion.ilike(search_val))
        )

    if start_date:
        q_consumos = q_consumos.where(Pago.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        q_consumos = q_consumos.where(Pago.fecha < end_dt)

    consumos = session.exec(q_consumos).all()

    # Consolidar movimientos
    movimientos = []
    tot_ingresos = Decimal("0")
    tot_egresos = Decimal("0")

    for r in recargas:
        monto_d = Decimal(str(r.monto or 0))
        tot_ingresos += monto_d
        movimientos.append({
            "id": r.id,
            "tipo": "INGRESO",
            "tipo_label": "Recarga",
            "fecha": r.fecha.isoformat() if hasattr(r.fecha, "isoformat") else str(r.fecha),
            "paciente": f"{r.paciente.nombres} {r.paciente.apellidos}" if r.paciente else "N/A",
            "paciente_id": r.paciente_id,
            "monto": float(monto_d),
            "metodo_pago": r.metodo_pago or "EFECTIVO",
            "concepto": r.concepto or "Abono a Billetera",
            "usuario": r.usuario.username if r.usuario else "Recepción",
            "referencia_id": f"Recarga #{r.id}"
        })

    for c in consumos:
        monto_d = Decimal(str(c.monto or 0))
        tot_egresos += monto_d
        atencion = session.get(Atencion, c.atencion_id) if c.atencion_id else None
        pac = atencion.paciente if atencion else None
        tratamientos_nombres = []
        if atencion:
            for det in session.exec(select(AtencionDetalle).where(AtencionDetalle.atencion_id == atencion.id)).all():
                trat = session.get(Tratamiento, det.tratamiento_id) if det.tratamiento_id else None
                if trat:
                    tratamientos_nombres.append(trat.nombre)
        concepto_desc = f"Pago Atención #{c.atencion_id}"
        if tratamientos_nombres:
            concepto_desc += f" ({', '.join(tratamientos_nombres[:2])})"

        movimientos.append({
            "id": c.id,
            "tipo": "EGRESO",
            "tipo_label": "Consumo en Cita",
            "fecha": c.fecha.isoformat() if hasattr(c.fecha, "isoformat") else str(c.fecha),
            "paciente": f"{pac.nombres} {pac.apellidos}" if pac else "N/A",
            "paciente_id": pac.id if pac else None,
            "monto": float(monto_d),
            "metodo_pago": "ABONO_USADO",
            "concepto": concepto_desc,
            "usuario": "Recepción",
            "referencia_id": f"Cita #{c.atencion_id}"
        })

    # Ordenar por fecha descendente
    movimientos.sort(key=lambda x: str(x["fecha"]), reverse=True)

    # Saldo acumulado activo actual de pacientes de la sucursal
    q_saldo_vigente = select(func.coalesce(func.sum(Paciente.saldo_favor), 0))
    if target_sucursal:
        q_saldo_vigente = q_saldo_vigente.where(Paciente.sucursal_id == target_sucursal)
    saldo_vigente = float(session.exec(q_saldo_vigente).first() or 0)

    # Paginación
    total_count = len(movimientos)
    skip = (page - 1) * size
    paginated_items = movimientos[skip:skip + size]

    return {
        "items": paginated_items,
        "total": total_count,
        "page": page,
        "size": size,
        "resumen": {
            "total_ingresos": float(tot_ingresos),
            "total_egresos": float(tot_egresos),
            "diferencia_periodo": float(tot_ingresos - tot_egresos),
            "saldo_vigente_actual": saldo_vigente
        }
    }


@app.get("/api/users/me")
def read_users_me(current_user: User = Depends(get_current_user)):
    return current_user

@app.post("/api/atenciones/{atencion_id}/validar")
def validar_atencion(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    # Eager load relationships for inventory logic
    atencion = session.exec(
        select(Atencion)
        .where(Atencion.id == atencion_id)
        .options(
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento).selectinload(Tratamiento.insumos_requeridos).selectinload(Receta.insumo)
        )
    ).first()
    
    if atencion:
        check_periodo_abierto(session, atencion.fecha, sucursal_id=atencion.sucursal_id)
        if atencion.validado:
             return {"message": "Ya estaba validado"}
             
        atencion.validado = True
        atencion.estado = "FINALIZADO"
        
        # --- INVENTORY DEDUCTION (Manual) ---
        process_stock_deduction(atencion, session)

        # --- WALLET DEDUCTION ---
        # Removido: Ahora el descuento ocurre en tiempo real durante la edición (sync_pagos)

        session.add(atencion)
        session.commit()
    return {"message": "Validado con éxito"}

@app.get("/api/reportes/reporte-doctores")
def reporte_doctores(
    start_date: str = None,
    end_date: str = None,
    doctor_id: Optional[int] = None,
    tratamiento_id: Optional[int] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Detailed doctor commission report.
    Returns one row per AtencionDetalle with:
    fecha, doctor, tratamiento, valor_cancelado (treatment value),
    pct_comision, valor_comision (theoretical), valor_comision_pagada, comision_pendiente.
    """
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    q = (
        select(AtencionDetalle)
        .join(Atencion)
        .where(Atencion.sucursal_id == user.sucursal_id)
        .options(
            selectinload(AtencionDetalle.doctor),
            selectinload(AtencionDetalle.tratamiento),
            selectinload(AtencionDetalle.atencion).selectinload(Atencion.pagos),
            selectinload(AtencionDetalle.atencion).selectinload(Atencion.detalles)
        )
        .order_by(Atencion.fecha.asc())
    )
    if start_date:
        q = q.where(Atencion.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        q = q.where(Atencion.fecha < end_dt)
    if doctor_id:
        q = q.where(AtencionDetalle.doctor_id == doctor_id)
    if tratamiento_id:
        q = q.where(AtencionDetalle.tratamiento_id == tratamiento_id)

    detalles = session.exec(q).all()

    filas = []
    for d in detalles:
        valor_trat_total = float(d.total_calculado)
        
        # Calculate proportional collected value based on attention payments
        fraction = 1.0
        if d.atencion:
            total_atencion_val = float(d.atencion.total_atencion_valor)
            total_pagado_val = float(d.atencion.total_pagado)
            if total_atencion_val > 0:
                fraction = min(total_pagado_val / total_atencion_val, 1.0)
            else:
                fraction = 0.0
                
        valor_cobrado = round(valor_trat_total * fraction, 2)
        pct          = float(d.porcentaje_comision)
        val_comision = round(valor_cobrado * pct / 100, 2)
        val_pagado   = round(float(d.comision_pagada_monto or 0), 2)
        pendiente    = round(val_comision - val_pagado, 2)
        filas.append({
            "fecha":               d.atencion.fecha.strftime("%Y-%m-%d") if d.atencion else "",
            "doctor":              f"{d.doctor.nombres} {d.doctor.apellidos}" if d.doctor else "—",
            "tratamiento":         d.tratamiento.nombre if d.tratamiento else "—",
            "valor_cancelado":     valor_cobrado,
            "pct_comision":        pct,
            "valor_comision":      val_comision,
            "valor_comision_pagada": val_pagado,
            "comision_pendiente":  max(pendiente, 0)
        })

    totales = {
        "valor_cancelado":       round(sum(f["valor_cancelado"]       for f in filas), 2),
        "valor_comision":        round(sum(f["valor_comision"]        for f in filas), 2),
        "valor_comision_pagada": round(sum(f["valor_comision_pagada"] for f in filas), 2),
        "comision_pendiente":    round(sum(f["comision_pendiente"]    for f in filas), 2),
    }

    return {"filas": filas, "totales": totales}

@app.get("/api/reportes/tratamientos-en-curso")
def reporte_tratamientos_en_curso(
    start_date: str = None,
    end_date: str = None,
    tratamiento_id: Optional[int] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Two blocks:
    1. Patients who STARTED a treatment within the date range (new starters).
    2. Patients currently ACTIVE in a treatment (regardless of date).
    Both filterable by tratamiento.
    """
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    # --- Block 1: new starters in period ---
    q_new = (
        select(TratamientoEnCurso)
        .options(
            selectinload(TratamientoEnCurso.paciente),
            selectinload(TratamientoEnCurso.tratamiento)
        )
        .order_by(TratamientoEnCurso.fecha_inicio.asc())
    )
    if start_date:
        q_new = q_new.where(TratamientoEnCurso.fecha_inicio >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        q_new = q_new.where(TratamientoEnCurso.fecha_inicio < end_dt)
    if tratamiento_id:
        q_new = q_new.where(TratamientoEnCurso.tratamiento_id == tratamiento_id)

    nuevos = session.exec(q_new).all()
    nuevos_list = [
        {
            "id": r.id,
            "paciente": r.paciente.nombre_mostrar if r.paciente else "—",
            "historia_clinica": r.paciente.historia_clinica if r.paciente else "—",
            "tratamiento": r.tratamiento.nombre if r.tratamiento else "—",
            "fecha_inicio": r.fecha_inicio.strftime("%Y-%m-%d"),
            "activo": r.activo,
            "fecha_fin": r.fecha_fin.strftime("%Y-%m-%d") if r.fecha_fin else None,
        }
        for r in nuevos
    ]

    # --- Block 2: currently active (no date filter, only tratamiento filter) ---
    q_activos = (
        select(TratamientoEnCurso)
        .where(TratamientoEnCurso.activo == True)
        .options(
            selectinload(TratamientoEnCurso.paciente),
            selectinload(TratamientoEnCurso.tratamiento)
        )
        .order_by(TratamientoEnCurso.tratamiento_id, TratamientoEnCurso.fecha_inicio.asc())
    )
    if tratamiento_id:
        q_activos = q_activos.where(TratamientoEnCurso.tratamiento_id == tratamiento_id)

    activos = session.exec(q_activos).all()

    # Group by tratamiento for summary
    resumen_activos: dict = {}
    activos_list = []
    for r in activos:
        t_nombre = r.tratamiento.nombre if r.tratamiento else "—"
        resumen_activos[t_nombre] = resumen_activos.get(t_nombre, 0) + 1
        activos_list.append({
            "id": r.id,
            "paciente": r.paciente.nombre_mostrar if r.paciente else "—",
            "historia_clinica": r.paciente.historia_clinica if r.paciente else "—",
            "tratamiento": t_nombre,
            "fecha_inicio": r.fecha_inicio.strftime("%Y-%m-%d"),
        })

    resumen_list = [{"tratamiento": k, "total": v} for k, v in sorted(resumen_activos.items())]

    return {
        "nuevos": nuevos_list,
        "activos": activos_list,
        "resumen_activos": resumen_list,
        "total_nuevos": len(nuevos_list),
        "total_activos": len(activos_list),
    }

@app.get("/api/reportes/pacientes-por-tratamiento")
def reporte_pacientes_tratamiento(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    # Reporte Real: Pacientes Activos en Tratamiento
    results = session.exec(
        select(Tratamiento.nombre, func.count(TratamientoEnCurso.id))
        .join(TratamientoEnCurso, Tratamiento.id == TratamientoEnCurso.tratamiento_id)
        .where(TratamientoEnCurso.activo == True)
        .group_by(Tratamiento.id)
    ).all()
    
    data = [{"nombre": r[0], "total_pacientes": r[1]} for r in results]
    return data

@app.get("/api/reportes/ingresos-mensuales")
def reporte_ingresos_mensuales(start_date: str = None, end_date: str = None, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")
        
    query_pagos = select(Pago)
    if user.sucursal_id:
        query_pagos = query_pagos.join(Atencion).where(Atencion.sucursal_id == user.sucursal_id)
        
    if start_date:
        query_pagos = query_pagos.where(Pago.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_pagos = query_pagos.where(Pago.fecha < end_dt)
        
    pagos = session.exec(query_pagos).all()

    query_abonos = select(HistorialAbono).where(HistorialAbono.atencion_id == None)
    if user.sucursal_id:
        query_abonos = query_abonos.join(Paciente, HistorialAbono.paciente_id == Paciente.id).where(Paciente.sucursal_id == user.sucursal_id)
    if start_date:
        query_abonos = query_abonos.where(HistorialAbono.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_abonos = query_abonos.where(HistorialAbono.fecha < end_dt)
        
    abonos_logs = session.exec(query_abonos).all()

    ingresos_por_mes = {}
    
    for p in pagos:
        mes_key = p.fecha.strftime("%Y-%m")
        if mes_key not in ingresos_por_mes:
            ingresos_por_mes[mes_key] = 0.0
        ingresos_por_mes[mes_key] += float(p.monto)
        
    for log in abonos_logs:
        mes_key = log.fecha.strftime("%Y-%m")
        if mes_key not in ingresos_por_mes:
            ingresos_por_mes[mes_key] = 0.0
        ingresos_por_mes[mes_key] += float(log.monto)

    # 3. Otros Ingresos (registrados como Gasto con tipo='INGRESO')
    query_otros = select(Gasto).where(Gasto.tipo == "INGRESO")
    if user.sucursal_id:
        query_otros = query_otros.where(Gasto.sucursal_id == user.sucursal_id)
    if start_date:
        query_otros = query_otros.where(Gasto.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_otros = query_otros.where(Gasto.fecha < end_dt)
    otros_list = session.exec(query_otros).all()
    for g in otros_list:
        mes_key = g.fecha.strftime("%Y-%m")
        if mes_key not in ingresos_por_mes:
            ingresos_por_mes[mes_key] = 0.0
        ingresos_por_mes[mes_key] += float(g.monto)

    ingresos_list = [{"mes": k, "total": round(v, 2)} for k, v in sorted(ingresos_por_mes.items())]

    # Part 2: Produccion por doctor
    query_detalles = select(AtencionDetalle).join(Atencion).where(Atencion.validado == True).where(AtencionDetalle.doctor_id != None)
    if user.sucursal_id:
        query_detalles = query_detalles.where(Atencion.sucursal_id == user.sucursal_id)
        
    if start_date:
        query_detalles = query_detalles.where(Atencion.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_detalles = query_detalles.where(Atencion.fecha < end_dt)
        
    query_detalles = query_detalles.options(selectinload(AtencionDetalle.doctor), selectinload(AtencionDetalle.tratamiento))
    detalles = session.exec(query_detalles).all()

    doctores_prod = {}
    for d in detalles:
        doc_id = d.doctor_id
        if doc_id not in doctores_prod:
            doctores_prod[doc_id] = {
                "doctor_id": doc_id,
                "nombre": f"{d.doctor.nombres} {d.doctor.apellidos}" if d.doctor else "Desconocido",
                "total_producido": 0.0,
                "tratamientos": {}
            }
        
        val = float(d.total_calculado)
        doctores_prod[doc_id]["total_producido"] += val
        
        t_nombre = d.tratamiento.nombre if d.tratamiento else "Otro"
        if t_nombre not in doctores_prod[doc_id]["tratamientos"]:
             doctores_prod[doc_id]["tratamientos"][t_nombre] = 0.0
        doctores_prod[doc_id]["tratamientos"][t_nombre] += val

    for doc_id, prod in doctores_prod.items():
        trats = []
        for t_k, t_v in prod["tratamientos"].items():
            trats.append({"nombre": t_k, "monto": round(t_v, 2)})
        trats.sort(key=lambda x: x["monto"], reverse=True)
        prod["tratamientos"] = trats
        prod["total_producido"] = round(prod["total_producido"], 2)

    doctores_list = list(doctores_prod.values())
    doctores_list.sort(key=lambda x: x["total_producido"], reverse=True)

    return {
        "ingresos_mensuales": ingresos_list,
        "produccion_doctores": doctores_list
    }

@app.get("/api/reportes/flujo-caja-mensual")
def get_flujo_caja_mensual(
    anio: int = Query(..., description="Año del reporte"),
    mes: int = Query(..., description="Mes del reporte (1-12)"),
    sucursal_id: Optional[int] = Query(None, description="ID opcional de sucursal"),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Reporte estricto de Flujo de Caja Mensual según formato solicitado:
    Saldo mes anterior + Ingresos (Tratamientos, Otros) - Egresos (Sueldo, Comisiones, etc.) - Dividendo socios = Totales
    Desglosado por EF, Transferencia, TC, ABONOS y Total.
    """
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No autorizado")

    target_sucursal = sucursal_id if (user.role == "admin" and sucursal_id) else user.sucursal_id
    if not target_sucursal:
        raise HTTPException(status_code=400, detail="Sucursal no asignada")

    import calendar
    from decimal import Decimal
    
    start_dt = datetime(anio, mes, 1)
    if mes == 12:
        end_dt = datetime(anio + 1, 1, 1)
    else:
        end_dt = datetime(anio, mes + 1, 1)

    # 1. SALDO MES ANTERIOR
    q_p_prev = (
        select(Pago.forma_pago, func.coalesce(func.sum(Pago.monto), 0))
        .join(Atencion)
        .where(Atencion.sucursal_id == target_sucursal)
        .where(Pago.fecha < start_dt)
        .group_by(Pago.forma_pago)
    )
    p_prev = {}
    for fp, val in session.exec(q_p_prev).all():
        k = (fp or "").strip().upper()
        p_prev[k] = p_prev.get(k, Decimal("0")) + Decimal(str(val))

    q_ab_prev = (
        select(HistorialAbono.metodo_pago, func.coalesce(func.sum(HistorialAbono.monto), 0))
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == target_sucursal)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha < start_dt)
        .group_by(HistorialAbono.metodo_pago)
    )
    ab_prev = {}
    for met, val in session.exec(q_ab_prev).all():
        k = (met or "").strip().upper()
        ab_prev[k] = ab_prev.get(k, Decimal("0")) + Decimal(str(val))

    q_oi_prev = (
        select(Gasto.metodo_pago, func.coalesce(func.sum(Gasto.monto), 0))
        .where(Gasto.sucursal_id == target_sucursal)
        .where(Gasto.tipo == "INGRESO")
        .where(Gasto.fecha < start_dt)
        .group_by(Gasto.metodo_pago)
    )
    oi_prev = {}
    for met, val in session.exec(q_oi_prev).all():
        k = (met or "").strip().upper()
        oi_prev[k] = oi_prev.get(k, Decimal("0")) + Decimal(str(val))

    q_eg_prev = (
        select(Gasto.metodo_pago, func.coalesce(func.sum(Gasto.monto), 0))
        .where(Gasto.sucursal_id == target_sucursal)
        .where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
        .where(Gasto.fecha < start_dt)
        .group_by(Gasto.metodo_pago)
    )
    eg_prev = {}
    for met, val in session.exec(q_eg_prev).all():
        k = (met or "").strip().upper()
        eg_prev[k] = eg_prev.get(k, Decimal("0")) + Decimal(str(val))

    prev_ef = p_prev.get("EF", Decimal("0")) + ab_prev.get("EFECTIVO", Decimal("0")) + oi_prev.get("EFECTIVO", Decimal("0")) - eg_prev.get("EFECTIVO", Decimal("0"))
    prev_tr = p_prev.get("TR", Decimal("0")) + ab_prev.get("TRANSFERENCIA", Decimal("0")) + oi_prev.get("TRANSFERENCIA", Decimal("0")) - eg_prev.get("TRANSFERENCIA", Decimal("0"))
    prev_tc = p_prev.get("TC", Decimal("0")) + ab_prev.get("TARJETA", Decimal("0")) + oi_prev.get("TARJETA", Decimal("0")) - eg_prev.get("TARJETA", Decimal("0"))

    # Saldo histórico real en billeteras de abonos directos de los pacientes (atencion_id == None)
    q_all_ab_prev = (
        select(func.coalesce(func.sum(HistorialAbono.monto), 0))
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == target_sucursal)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha < start_dt)
    )
    all_ab_prev = Decimal(str(session.exec(q_all_ab_prev).first() or 0))
    q_direct_ab_pacs = (
        select(HistorialAbono.paciente_id)
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == target_sucursal)
        .where(HistorialAbono.atencion_id == None)
        .distinct()
    )
    direct_ab_pac_ids = list(session.exec(q_direct_ab_pacs).all())
    if direct_ab_pac_ids:
        q_ab_used_prev = (
            select(func.coalesce(func.sum(Pago.monto), 0))
            .join(Atencion)
            .where(Atencion.sucursal_id == target_sucursal)
            .where(Atencion.paciente_id.in_(direct_ab_pac_ids))
            .where(func.upper(Pago.forma_pago) == "AB")
            .where(Pago.fecha < start_dt)
        )
        ab_used_prev = Decimal(str(session.exec(q_ab_used_prev).first() or 0))
    else:
        ab_used_prev = Decimal("0")
    prev_ab = max(Decimal("0"), all_ab_prev - ab_used_prev)

    saldo_mes_anterior = {
        "ef": float(prev_ef),
        "transferencia": float(prev_tr),
        "tc": float(prev_tc),
        "abonos": float(prev_ab),
        "total": float(prev_ef + prev_tr + prev_tc)
    }

    # 2. INGRESOS DEL MES
    q_p_mes = (
        select(Pago.forma_pago, func.coalesce(func.sum(Pago.monto), 0))
        .join(Atencion)
        .where(Atencion.sucursal_id == target_sucursal)
        .where(Pago.fecha >= start_dt)
        .where(Pago.fecha < end_dt)
        .group_by(Pago.forma_pago)
    )
    p_mes = {}
    for fp, val in session.exec(q_p_mes).all():
        k = (fp or "").strip().upper()
        p_mes[k] = p_mes.get(k, Decimal("0")) + Decimal(str(val))

    ingresos_tratamiento = {
        "ef": float(p_mes.get("EF", Decimal("0"))),
        "transferencia": float(p_mes.get("TR", Decimal("0"))),
        "tc": float(p_mes.get("TC", Decimal("0"))),
        "abonos": float(p_mes.get("AB", Decimal("0"))),
        "total": float(p_mes.get("EF", Decimal("0")) + p_mes.get("TR", Decimal("0")) + p_mes.get("TC", Decimal("0")))
    }

    q_oi_mes = (
        select(Gasto.metodo_pago, func.coalesce(func.sum(Gasto.monto), 0))
        .where(Gasto.sucursal_id == target_sucursal)
        .where(Gasto.tipo == "INGRESO")
        .where(Gasto.fecha >= start_dt)
        .where(Gasto.fecha < end_dt)
        .group_by(Gasto.metodo_pago)
    )
    oi_mes = {}
    for met, val in session.exec(q_oi_mes).all():
        k = (met or "").strip().upper()
        oi_mes[k] = oi_mes.get(k, Decimal("0")) + Decimal(str(val))

    q_ab_mes = (
        select(HistorialAbono.metodo_pago, func.coalesce(func.sum(HistorialAbono.monto), 0))
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == target_sucursal)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha >= start_dt)
        .where(HistorialAbono.fecha < end_dt)
        .group_by(HistorialAbono.metodo_pago)
    )
    ab_mes = {}
    for met, val in session.exec(q_ab_mes).all():
        k = (met or "").strip().upper()
        ab_mes[k] = ab_mes.get(k, Decimal("0")) + Decimal(str(val))

    # Total de recargas directas a billetera en el mes (coherente con Cuadre Diario y Otros Ingresos)
    q_all_ab_mes = (
        select(func.coalesce(func.sum(HistorialAbono.monto), 0))
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == target_sucursal)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha >= start_dt)
        .where(HistorialAbono.fecha < end_dt)
    )
    total_nuevos_abonos = Decimal(str(session.exec(q_all_ab_mes).first() or 0))

    otros_ef = oi_mes.get("EFECTIVO", Decimal("0")) + ab_mes.get("EFECTIVO", Decimal("0"))
    otros_tr = oi_mes.get("TRANSFERENCIA", Decimal("0")) + ab_mes.get("TRANSFERENCIA", Decimal("0"))
    otros_tc = oi_mes.get("TARJETA", Decimal("0")) + ab_mes.get("TARJETA", Decimal("0"))

    otros_ingresos = {
        "ef": float(otros_ef),
        "transferencia": float(otros_tr),
        "tc": float(otros_tc),
        "abonos": float(total_nuevos_abonos),
        "total": float(otros_ef + otros_tr + otros_tc)
    }

    total_ingresos = {
        "ef": float(Decimal(str(ingresos_tratamiento["ef"])) + otros_ef),
        "transferencia": float(Decimal(str(ingresos_tratamiento["transferencia"])) + otros_tr),
        "tc": float(Decimal(str(ingresos_tratamiento["tc"])) + otros_tc),
        "abonos": float(total_nuevos_abonos),
        "total": float(Decimal(str(ingresos_tratamiento["total"])) + Decimal(str(otros_ingresos["total"])))
    }

    # 3. EGRESOS DEL MES (Categorías operativas)
    q_gastos = (
        select(Gasto.categoria, Gasto.metodo_pago, func.coalesce(func.sum(Gasto.monto), 0))
        .where(Gasto.sucursal_id == target_sucursal)
        .where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
        .where(func.upper(func.coalesce(Gasto.categoria, '')) != 'RETIRO SOCIOS')
        .where(Gasto.fecha >= start_dt)
        .where(Gasto.fecha < end_dt)
        .group_by(Gasto.categoria, Gasto.metodo_pago)
    )
    g_rows = session.exec(q_gastos).all()

    egresos_por_cat = {}
    for cat, met, monto in g_rows:
        cat_name = (cat or "Otros").strip().title()
        if "Sueldo" in cat_name or "Fijo" in cat_name:
            cat_name = "Sueldo Fijo"
        elif "Comision" in cat_name:
            cat_name = "Comisiones"
        
        if cat_name not in egresos_por_cat:
            egresos_por_cat[cat_name] = {"categoria": cat_name, "ef": Decimal("0"), "transferencia": Decimal("0"), "tc": Decimal("0"), "abonos": Decimal("0"), "total": Decimal("0")}
        
        m_upper = (met or "").strip().upper()
        val = Decimal(str(monto))
        if "EFECTIVO" in m_upper:
            egresos_por_cat[cat_name]["ef"] += val
        elif "TRANSFERENCIA" in m_upper:
            egresos_por_cat[cat_name]["transferencia"] += val
        elif "TARJETA" in m_upper:
            egresos_por_cat[cat_name]["tc"] += val
        else:
            egresos_por_cat[cat_name]["ef"] += val
        egresos_por_cat[cat_name]["total"] += val

    egresos_lista = []
    for cp in ["Sueldo Fijo", "Comisiones"]:
        if cp in egresos_por_cat:
            cdata = egresos_por_cat.pop(cp)
            egresos_lista.append({
                "categoria": cp,
                "ef": float(cdata["ef"]),
                "transferencia": float(cdata["transferencia"]),
                "tc": float(cdata["tc"]),
                "abonos": 0.0,
                "total": float(cdata["total"])
            })
        else:
            egresos_lista.append({
                "categoria": cp, "ef": 0.0, "transferencia": 0.0, "tc": 0.0, "abonos": 0.0, "total": 0.0
            })
    
    for ck in sorted(egresos_por_cat.keys()):
        cdata = egresos_por_cat[ck]
        egresos_lista.append({
            "categoria": ck,
            "ef": float(cdata["ef"]),
            "transferencia": float(cdata["transferencia"]),
            "tc": float(cdata["tc"]),
            "abonos": 0.0,
            "total": float(cdata["total"])
        })

    tot_egr_ef = sum(Decimal(str(e["ef"])) for e in egresos_lista)
    tot_egr_tr = sum(Decimal(str(e["transferencia"])) for e in egresos_lista)
    tot_egr_tc = sum(Decimal(str(e["tc"])) for e in egresos_lista)
    tot_egr_tot = sum(Decimal(str(e["total"])) for e in egresos_lista)
    total_egresos = {
        "ef": float(tot_egr_ef),
        "transferencia": float(tot_egr_tr),
        "tc": float(tot_egr_tc),
        "abonos": 0.0,
        "total": float(tot_egr_tot)
    }

    # 4. DIVIDENDO DE SOCIOS
    q_socios = (
        select(Gasto.metodo_pago, func.coalesce(func.sum(Gasto.monto), 0))
        .where(Gasto.sucursal_id == target_sucursal)
        .where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
        .where(func.upper(Gasto.categoria) == "RETIRO SOCIOS")
        .where(Gasto.fecha >= start_dt)
        .where(Gasto.fecha < end_dt)
        .group_by(Gasto.metodo_pago)
    )
    s_rows = session.exec(q_socios).all()
    div_ef = Decimal("0")
    div_tr = Decimal("0")
    div_tc = Decimal("0")
    for met, monto in s_rows:
        m_upper = (met or "").strip().upper()
        val = Decimal(str(monto))
        if "EFECTIVO" in m_upper:
            div_ef += val
        elif "TRANSFERENCIA" in m_upper:
            div_tr += val
        elif "TARJETA" in m_upper:
            div_tc += val
        else:
            div_tr += val
    
    dividendo_socios = {
        "ef": float(div_ef),
        "transferencia": float(div_tr),
        "tc": float(div_tc),
        "abonos": 0.0,
        "total": float(div_ef + div_tr + div_tc)
    }

    # 5. TOTALES (Saldo Final que pasa al siguiente mes)
    tot_ef = prev_ef + Decimal(str(total_ingresos["ef"])) - tot_egr_ef - div_ef
    tot_tr = prev_tr + Decimal(str(total_ingresos["transferencia"])) - tot_egr_tr - div_tr
    tot_tc = prev_tc + Decimal(str(total_ingresos["tc"])) - tot_egr_tc - div_tc
    if direct_ab_pac_ids:
        q_ab_used_mes = (
            select(func.coalesce(func.sum(Pago.monto), 0))
            .join(Atencion)
            .where(Atencion.sucursal_id == target_sucursal)
            .where(Atencion.paciente_id.in_(direct_ab_pac_ids))
            .where(func.upper(Pago.forma_pago) == "AB")
            .where(Pago.fecha >= start_dt)
            .where(Pago.fecha < end_dt)
        )
        ab_used_mes = Decimal(str(session.exec(q_ab_used_mes).first() or 0))
    else:
        ab_used_mes = Decimal("0")
    tot_ab = max(Decimal("0"), prev_ab + total_nuevos_abonos - ab_used_mes)

    totales = {
        "ef": float(tot_ef),
        "transferencia": float(tot_tr),
        "tc": float(tot_tc),
        "abonos": float(tot_ab),
        "total": float(tot_ef + tot_tr + tot_tc)
    }

    return {
        "anio": anio,
        "mes": mes,
        "sucursal_id": target_sucursal,
        "saldo_mes_anterior": saldo_mes_anterior,
        "ingresos_tratamiento": ingresos_tratamiento,
        "otros_ingresos": otros_ingresos,
        "total_ingresos": total_ingresos,
        "egresos_lista": egresos_lista,
        "total_egresos": total_egresos,
        "dividendo_socios": dividendo_socios,
        "totales": totales
    }

@app.get("/api/reportes/flujo-caja-global")
def reporte_flujo_caja_global(start_date: str = None, end_date: str = None, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Returns total income (excluding 'AB' payments) and total expenses.
    """
    if user.role == "doctor":
        raise HTTPException(status_code=403, detail="No autorizado")

    # 1. Ingresos: Pagos (forma_pago != 'AB')
    query_pagos = select(Pago).join(Atencion).where(Atencion.sucursal_id == user.sucursal_id).where(Pago.forma_pago != 'AB')
    if start_date:
        query_pagos = query_pagos.where(Pago.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_pagos = query_pagos.where(Pago.fecha < end_dt)
        
    pagos = session.exec(query_pagos).all()
    total_ingresos = sum(float(p.monto) for p in pagos)
    
    # 2. Egresos: Gastos
    query_gastos = select(Gasto).where(Gasto.sucursal_id == user.sucursal_id)
    if start_date:
        query_gastos = query_gastos.where(Gasto.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query_gastos = query_gastos.where(Gasto.fecha < end_dt)
        
    gastos = session.exec(query_gastos).all()
    
    # Separar egresos de otros ingresos
    otros_ingresos = sum(float(g.monto) for g in gastos if g.tipo == "INGRESO")
    egresos_operativos = sum(float(g.monto) for g in gastos if g.tipo != "INGRESO")
    
    total_ingresos += otros_ingresos
    total_egresos = egresos_operativos
    
    saldo_neto = total_ingresos - total_egresos
    
    return {
        "ingresos": total_ingresos,
        "egresos": total_egresos,
        "saldo_neto": saldo_neto
    }

@app.get("/api/reportes/financiero-completo")
def reporte_financiero_completo(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Returns a comprehensive JSON with all attentions, details, and payments
    for Excel export.
    """
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    # Load everything needed
    atenciones = session.exec(
        select(Atencion)
        .options(
            selectinload(Atencion.paciente),
            selectinload(Atencion.doctor),
            selectinload(Atencion.sucursal),
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.doctor),
            selectinload(Atencion.pagos)
        )
        .order_by(Atencion.fecha.desc())
    ).all()

    report_results = []
    for at in atenciones:
        report_results.append({
            "id": at.id,
            "fecha": at.fecha.isoformat(),
            "estado": at.estado,
            "paciente": f"{at.paciente.nombres} {at.paciente.apellidos}" if at.paciente else "N/A",
            "paciente_id": at.paciente.numero_identificacion if at.paciente else "N/A",
            "doctor_principal": f"{at.doctor.nombres} {at.doctor.apellidos}" if at.doctor else "N/A",
            "sucursal": at.sucursal.nombre if at.sucursal else "N/A",
            "observaciones": at.observaciones,
            "detalles": [
                {
                    "tratamiento": d.tratamiento.nombre if d.tratamiento else "Desconocido",
                    "doctor_procedimiento": f"{d.doctor.nombres} {d.doctor.apellidos}" if d.doctor else "N/A",
                    "cantidad": d.cantidad,
                    "precio_unitario": float(d.precio_unitario),
                    "total": float(d.total_calculado)
                } for d in at.detalles
            ],
            "pagos": [
                {
                    "fecha": p.fecha.isoformat(),
                    "forma_pago": p.forma_pago,
                    "monto": float(p.monto),
                    "referencia": p.referencia
                } for p in at.pagos
            ]
        })

    return report_results

@app.get("/api/reportes/resumen-financiero")
def reporte_resumen_financiero(
    anio: Optional[int] = Query(None),
    mes: Optional[int] = Query(None),
    doctor_id: Optional[int] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Comprehensive financial report:
    - Income breakdown by treatment type (quantity + amount)
    - Income breakdown by doctor (with treatment detail)
    - Expense breakdown by category (NÓMINA, INSUMOS, SERVICIOS BÁSICOS, etc.)
    - Balance general
    """
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    check_year = anio
    check_month = mes

    if anio and mes:
        start_dt = datetime(anio, mes, 1)
        if mes == 12:
            end_dt = datetime(anio + 1, 1, 1)
        else:
            end_dt = datetime(anio, mes + 1, 1)
    else:
        today = datetime.now()
        start_dt = datetime(today.year, today.month, 1)
        if today.month == 12:
            end_dt = datetime(today.year + 1, 1, 1)
        else:
            end_dt = datetime(today.year, today.month + 1, 1)
        check_year = today.year
        check_month = today.month

    # 1. Load AtencionDetalles filtered by date, sucursal, optionally doctor
    q_detalles = (
        select(AtencionDetalle)
        .join(Atencion)
        .where(Atencion.sucursal_id == user.sucursal_id)
        .options(
            selectinload(AtencionDetalle.tratamiento),
            selectinload(AtencionDetalle.doctor)
        )
    )
    if start_dt:
        q_detalles = q_detalles.where(Atencion.fecha >= start_dt)
    if end_dt:
        q_detalles = q_detalles.where(Atencion.fecha < end_dt)
    if doctor_id:
        q_detalles = q_detalles.where(AtencionDetalle.doctor_id == doctor_id)

    detalles = session.exec(q_detalles).all()

    # Aggregate ingresos by treatment
    trat_map = {}
    for d in detalles:
        t_nombre = d.tratamiento.nombre if d.tratamiento else "Sin tratamiento"
        if t_nombre not in trat_map:
            trat_map[t_nombre] = {"nombre": t_nombre, "cantidad": 0, "monto_total": 0.0}
        trat_map[t_nombre]["cantidad"] += d.cantidad
        trat_map[t_nombre]["monto_total"] += float(d.total_calculado)

    ingresos_por_tratamiento = sorted(trat_map.values(), key=lambda x: x["monto_total"], reverse=True)
    for i in ingresos_por_tratamiento:
        i["monto_total"] = round(i["monto_total"], 2)
    total_produccion = round(sum(i["monto_total"] for i in ingresos_por_tratamiento), 2)

    # Aggregate ingresos by doctor
    doc_map = {}
    for d in detalles:
        if not d.doctor_id:
            continue
        doc_id = d.doctor_id
        if doc_id not in doc_map:
            doc_nombre = f"{d.doctor.nombres} {d.doctor.apellidos}" if d.doctor else "Desconocido"
            doc_map[doc_id] = {"doctor_id": doc_id, "nombre": doc_nombre, "total": 0.0, "tratamientos": {}}
        t_nombre = d.tratamiento.nombre if d.tratamiento else "Sin tratamiento"
        monto = float(d.total_calculado)
        doc_map[doc_id]["total"] += monto
        if t_nombre not in doc_map[doc_id]["tratamientos"]:
            doc_map[doc_id]["tratamientos"][t_nombre] = {"nombre": t_nombre, "cantidad": 0, "monto": 0.0}
        doc_map[doc_id]["tratamientos"][t_nombre]["cantidad"] += d.cantidad
        doc_map[doc_id]["tratamientos"][t_nombre]["monto"] += monto

    ingresos_por_doctor = []
    for doc_id, data in doc_map.items():
        trats = sorted(data["tratamientos"].values(), key=lambda x: x["monto"], reverse=True)
        for t in trats:
            t["monto"] = round(t["monto"], 2)
        ingresos_por_doctor.append({
            "doctor_id": doc_id,
            "nombre": data["nombre"],
            "total": round(data["total"], 2),
            "tratamientos": trats
        })
    ingresos_por_doctor.sort(key=lambda x: x["total"], reverse=True)

    # 2. Total payments actually collected
    q_pagos = (
        select(Pago)
        .join(Atencion)
        .where(Atencion.sucursal_id == user.sucursal_id)
    )
    if start_dt:
        q_pagos = q_pagos.where(Pago.fecha >= start_dt)
    if end_dt:
        q_pagos = q_pagos.where(Pago.fecha < end_dt)
    pagos = session.exec(q_pagos).all()
    
    # Obtener otros ingresos (tipo='INGRESO')
    q_otros = select(Gasto).where(Gasto.sucursal_id == user.sucursal_id).where(Gasto.tipo == "INGRESO")
    if start_dt:
        q_otros = q_otros.where(Gasto.fecha >= start_dt)
    if end_dt:
        q_otros = q_otros.where(Gasto.fecha < end_dt)
    otros_ingresos = session.exec(q_otros).all()
    total_otros = sum(float(g.monto) for g in otros_ingresos)
    
    total_cobrado = round(sum(float(p.monto) for p in pagos) + total_otros, 2)

    # 3. Gastos por categoría (excluyendo tipo='INGRESO')
    q_gastos = select(Gasto).where(Gasto.sucursal_id == user.sucursal_id).where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
    if start_dt:
        q_gastos = q_gastos.where(Gasto.fecha >= start_dt)
    if end_dt:
        q_gastos = q_gastos.where(Gasto.fecha < end_dt)
    gastos = session.exec(q_gastos).all()

    cat_map = {}
    for g in gastos:
        cat = g.categoria or "GENERAL"
        cat_map[cat] = cat_map.get(cat, 0.0) + float(g.monto)

    # Exclude RETIRO SOCIOS from operating expenses list and subtotal
    gastos_operativos_map = {k: v for k, v in cat_map.items() if k != "RETIRO SOCIOS"}
    gastos_por_categoria = [{"categoria": k, "total": round(v, 2)} for k, v in gastos_operativos_map.items()]
    gastos_por_categoria.sort(key=lambda x: x["total"], reverse=True)
    total_gastos = round(sum(g["total"] for g in gastos_por_categoria), 2)

    # Load partners and aggregate utility sharing details
    from sqlmodel import or_
    query = select(Socio).where(Socio.activo == True)
    if user.sucursal_id:
        query = query.where(or_(Socio.sucursal_id == user.sucursal_id, Socio.sucursal_id == None))
    socios = session.exec(query.order_by(Socio.nombre)).all()
    distribucion_socios = []
    total_retiros = 0.0
    total_correspondiente = 0.0

    balance_clinica = float(total_cobrado - total_gastos)

    for s in socios:
        # Determine percentage for the period
        pct = float(s.porcentaje_base)
        if check_year and check_month:
            q_sp = (
                select(SocioParticipacion)
                .where(SocioParticipacion.socio_id == s.id)
                .where(SocioParticipacion.anio == check_year)
                .where(SocioParticipacion.mes == check_month)
            )
            sp = session.exec(q_sp).first()
            if sp:
                pct = float(sp.porcentaje)

        # Corresponding utility share for this period
        util_corr = balance_clinica * (pct / 100.0)

        # Actual withdrawals during this period
        q_ret = (
            select(func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == user.sucursal_id)
            .where(Gasto.categoria == "RETIRO SOCIOS")
            .where(Gasto.socio_id == s.id)
        )
        if start_dt:
            q_ret = q_ret.where(Gasto.fecha >= start_dt)
        if end_dt:
            q_ret = q_ret.where(Gasto.fecha < end_dt)
        ret_val = session.exec(q_ret).first()
        ret_monto = float(ret_val) if ret_val is not None else 0.0

        pendiente = util_corr - ret_monto

        distribucion_socios.append({
            "socio_id": s.id,
            "nombre": s.nombre,
            "porcentaje": pct,
            "utilidad_correspondiente": round(util_corr, 2),
            "monto_retirado": round(ret_monto, 2),
            "pendiente_periodo": round(pendiente, 2)
        })

        total_retiros += ret_monto
        total_correspondiente += util_corr

    # Also handle any legacy/orphan RETIRO SOCIOS where socio_id was not set (if any)
    q_orphan = (
        select(func.sum(Gasto.monto))
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where(Gasto.categoria == "RETIRO SOCIOS")
        .where(Gasto.socio_id == None)
    )
    if start_dt:
        q_orphan = q_orphan.where(Gasto.fecha >= start_dt)
    if end_dt:
        q_orphan = q_orphan.where(Gasto.fecha < end_dt)
    orphan_val = session.exec(q_orphan).first()
    orphan_monto = float(orphan_val) if orphan_val is not None else 0.0
    if orphan_monto > 0.01:
        distribucion_socios.append({
            "socio_id": 0,
            "nombre": "Retiros Sin Socio (Legacy)",
            "porcentaje": 0.0,
            "utilidad_correspondiente": 0.0,
            "monto_retirado": round(orphan_monto, 2),
            "pendiente_periodo": round(-orphan_monto, 2)
        })
        total_retiros += orphan_monto

    return {
        "ingresos": {
            "total_produccion": total_produccion,
            "total_cobrado": total_cobrado,
            "por_tratamiento": ingresos_por_tratamiento,
            "por_doctor": ingresos_por_doctor
        },
        "gastos": {
            "total": total_gastos,
            "sueldo_fijo": round(cat_map.get("SUELDO FIJO", 0.0), 2),
            "comisiones": round(cat_map.get("COMISIONES", 0.0), 2),
            "nomina_legacy": round(cat_map.get("NÓMINA", 0.0), 2),
            "insumos": round(cat_map.get("INSUMOS", 0.0), 2),
            "servicios_basicos": round(cat_map.get("SERVICIOS BÁSICOS", 0.0), 2),
            "por_categoria": gastos_por_categoria
        },
        "balance": round(total_cobrado - total_gastos, 2),
        "distribucion_socios": distribucion_socios,
        "total_retiros": round(total_retiros, 2),
        "total_correspondiente": round(total_correspondiente, 2),
        "utilidad_pendiente": round(balance_clinica - total_retiros, 2)
    }


@app.get("/api/reportes/distribucion-utilidades")
def get_distribucion_utilidades(
    anio: int = Query(..., description="Año del reporte"),
    mes: int = Query(..., description="Mes del reporte (1-12)"),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos para ver reportes financieros")

    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")

    # Load all partners (both active and inactive to compute historical balances correctly)
    from sqlmodel import or_
    query = select(Socio)
    if user.sucursal_id:
        query = query.where(or_(Socio.sucursal_id == user.sucursal_id, Socio.sucursal_id == None))
    socios = session.exec(query.order_by(Socio.nombre)).all()
    if not socios:
        return {
            "anio": anio,
            "mes": mes,
            "utilidad_clinica": 0.0,
            "total_anticipos": 0.0,
            "ingresos_cobrados": 0.0,
            "gastos_operativos": 0.0,
            "socios": []
        }

    # Find earliest activity in database (Pago or Gasto) to start ledger calculation
    min_pago = session.exec(select(func.min(Pago.fecha)).join(Atencion).where(Atencion.sucursal_id == user.sucursal_id)).first()
    min_gasto = session.exec(select(func.min(Gasto.fecha)).where(Gasto.sucursal_id == user.sucursal_id)).first()
    
    dates = [d for d in [min_pago, min_gasto] if d is not None]
    if dates:
        earliest = min(dates)
        start_y = earliest.year
        start_m = earliest.month
    else:
        start_y = anio
        start_m = mes

    # Cap the start date loop at the requested year/month
    if start_y > anio or (start_y == anio and start_m > mes):
        start_y = anio
        start_m = mes

    # Ledger running balances initialized with starting balance
    running_balances = {s.id: Decimal(str(s.saldo_inicial_utilidades)) for s in socios}

    cur_y = start_y
    cur_m = start_m

    # Report specifics for the requested month
    report_socios = []
    utilidad_clinica_final = Decimal("0.00")
    total_anticipos_final = Decimal("0.00")
    ingresos_cobrados_final = Decimal("0.00")
    gastos_operativos_final = Decimal("0.00")

    while (cur_y < anio) or (cur_y == anio and cur_m <= mes):
        # Date boundaries for this month
        start_dt = datetime(cur_y, cur_m, 1)
        if cur_m == 12:
            end_dt = datetime(cur_y + 1, 1, 1)
        else:
            end_dt = datetime(cur_y, cur_m + 1, 1)

        # 1. Monthly collected income (Ingresos Cobrados)
        q_pagos = (
            select(func.sum(Pago.monto))
            .join(Atencion)
            .where(Atencion.sucursal_id == user.sucursal_id)
            .where(Pago.fecha >= start_dt)
            .where(Pago.fecha < end_dt)
        )
        pagos_raw = session.exec(q_pagos).first()
        total_cobrado_m = Decimal(str(pagos_raw)) if pagos_raw is not None else Decimal("0.00")

        # 1.1 Otros ingresos directos (tipo='INGRESO')
        q_otros = (
            select(func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == user.sucursal_id)
            .where(Gasto.tipo == "INGRESO")
            .where(Gasto.fecha >= start_dt)
            .where(Gasto.fecha < end_dt)
        )
        otros_raw = session.exec(q_otros).first()
        total_otros_m = Decimal(str(otros_raw)) if otros_raw is not None else Decimal("0.00")

        total_cobrado_m = total_cobrado_m + total_otros_m

        # 2. Operating expenses (excluding RETIRO SOCIOS and excluding tipo='INGRESO')
        q_gastos = (
            select(func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == user.sucursal_id)
            .where(Gasto.categoria != "RETIRO SOCIOS")
            .where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
            .where(Gasto.fecha >= start_dt)
            .where(Gasto.fecha < end_dt)
        )
        gastos_raw = session.exec(q_gastos).first()
        total_gastos_m = Decimal(str(gastos_raw)) if gastos_raw is not None else Decimal("0.00")

        # Net Profit of the clinic for this month
        utilidad_neta_m = total_cobrado_m - total_gastos_m

        # Record target month metrics
        if cur_y == anio and cur_m == mes:
            utilidad_clinica_final = utilidad_neta_m
            ingresos_cobrados_final = total_cobrado_m
            gastos_operativos_final = total_gastos_m

        # Calculate per-partner details
        for s in socios:
            # Get participation percentage for this month
            q_part = (
                select(SocioParticipacion)
                .where(SocioParticipacion.socio_id == s.id)
                .where(SocioParticipacion.anio == cur_y)
                .where(SocioParticipacion.mes == cur_m)
            )
            part = session.exec(q_part).first()
            pct = part.porcentaje if part is not None else Decimal(str(s.porcentaje_base))

            # Profit share for this month
            utilidad_socio_m = utilidad_neta_m * (pct / Decimal("100.00"))

            # Withdrawals / Advances in this month
            q_ret = (
                select(func.sum(Gasto.monto))
                .where(Gasto.sucursal_id == user.sucursal_id)
                .where(Gasto.categoria == "RETIRO SOCIOS")
                .where(Gasto.socio_id == s.id)
                .where(Gasto.fecha >= start_dt)
                .where(Gasto.fecha < end_dt)
            )
            ret_raw = session.exec(q_ret).first()
            ret_m = Decimal(str(ret_raw)) if ret_raw is not None else Decimal("0.00")

            if cur_y == anio and cur_m == mes:
                total_anticipos_final += ret_m
                
                beg_bal = running_balances[s.id]
                end_bal = beg_bal + utilidad_socio_m - ret_m
                
                report_socios.append({
                    "socio_id": s.id,
                    "nombre": s.nombre,
                    "porcentaje": float(pct),
                    "saldo_inicial": float(round(beg_bal, 2)),
                    "utilidad_mes": float(round(utilidad_socio_m, 2)),
                    "anticipos_mes": float(round(ret_m, 2)),
                    "saldo_acumulado": float(round(end_bal, 2))
                })
                
                # Update running balance
                running_balances[s.id] = end_bal
            else:
                # Accumulate historical changes
                running_balances[s.id] = running_balances[s.id] + utilidad_socio_m - ret_m

        # Increment calendar month
        if cur_m == 12:
            cur_y += 1
            cur_m = 1
        else:
            cur_m += 1

    # Filter final report list to only show active partners OR inactive partners who have a non-zero final balance
    filtered_report = []
    for r in report_socios:
        s_obj = next((s for s in socios if s.id == r["socio_id"]), None)
        is_active = s_obj.activo if s_obj else False
        if is_active or r["saldo_acumulado"] != 0.0 or r["anticipos_mes"] != 0.0 or r["utilidad_mes"] != 0.0:
            filtered_report.append(r)

    return {
        "anio": anio,
        "mes": mes,
        "utilidad_clinica": float(round(utilidad_clinica_final, 2)),
        "total_anticipos": float(round(total_anticipos_final, 2)),
        "ingresos_cobrados": float(round(ingresos_cobrados_final, 2)),
        "gastos_operativos": float(round(gastos_operativos_final, 2)),
        "socios": filtered_report
    }


@app.get("/api/reportes/ortodoncia")
def get_ortodoncia_seguimiento(
    estado_tratamiento: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    ORTHO_CODES = ['INSTAL', 'CNTRL', 'INSAUTLIG', 'INSAUTLIGA', 'CATLIG']

    stmt = (
        select(
            Paciente.id,
            Paciente.nombres,
            Paciente.apellidos,
            Paciente.historia_clinica,
            Paciente.telefono,
            Paciente.ortodoncia_activa,
            Paciente.ortodoncia_observacion,
            func.min(Atencion.fecha).label("primera_cita"),
            func.max(Atencion.fecha).label("ultima_cita"),
            func.count(Atencion.id.distinct()).label("total_atenciones")
        )
        .join(Atencion, Paciente.id == Atencion.paciente_id)
        .join(AtencionDetalle, Atencion.id == AtencionDetalle.atencion_id)
        .join(Tratamiento, AtencionDetalle.tratamiento_id == Tratamiento.id)
        .where(func.upper(Tratamiento.codigo).in_(ORTHO_CODES))
        .where(Atencion.sucursal_id == user.sucursal_id)
        .group_by(
            Paciente.id, Paciente.nombres, Paciente.apellidos,
            Paciente.historia_clinica, Paciente.telefono,
            Paciente.ortodoncia_activa, Paciente.ortodoncia_observacion
        )
        .order_by(func.max(Atencion.fecha).asc())
    )

    rows = session.exec(stmt).all()
    seen_ids = {r.id for r in rows}

    # Identificar tipo de brackets (Autoligado vs Convencional) por paciente
    codes_rows = session.exec(
        select(Atencion.paciente_id, func.upper(Tratamiento.codigo))
        .join(AtencionDetalle, Atencion.id == AtencionDetalle.atencion_id)
        .join(Tratamiento, AtencionDetalle.tratamiento_id == Tratamiento.id)
        .where(func.upper(Tratamiento.codigo).in_(ORTHO_CODES))
        .where(Atencion.sucursal_id == user.sucursal_id)
        .distinct()
    ).all()
    patient_codes = {}
    for pid, cod in codes_rows:
        patient_codes.setdefault(pid, set()).add(cod)

    # Incluir también pacientes marcados manualmente en ficha como ortodoncia activa o con observación de ortodoncia
    manual_pacs = session.exec(
        select(Paciente)
        .where(Paciente.sucursal_id == user.sucursal_id)
        .where(
            (Paciente.ortodoncia_activa == True) |
            ((Paciente.ortodoncia_observacion != None) & (Paciente.ortodoncia_observacion != ""))
        )
    ).all()

    now = datetime.now()
    result = []

    def build_entry(pid, nombres, apellidos, hc, tel, act, obs, primera, ultima, total_atns, tipo_brackets):
        dias_ausente = max(0, (now - ultima).days)
        meses_ausente = dias_ausente // 30
        if meses_ausente == 0:
            estado = "al_dia"
        elif meses_ausente == 1:
            estado = "reciente"
        elif meses_ausente == 2:
            estado = "riesgo"
        else:
            estado = "critico"

        return {
            "paciente_id": pid,
            "nombre": f"{nombres} {apellidos or ''}".strip(),
            "historia_clinica": hc,
            "telefono": tel or "",
            "primera_cita": primera.isoformat(),
            "ultima_cita": ultima.isoformat(),
            "total_atenciones": total_atns,
            "dias_ausente": dias_ausente,
            "meses_ausente": meses_ausente,
            "estado": estado,
            "ortodoncia_activa": bool(act),
            "ortodoncia_observacion": obs or "",
            "tipo_brackets": tipo_brackets
        }

    for row in rows:
        cods = patient_codes.get(row.id, set())
        if cods & {"INSAUTLIG", "INSAUTLIGA", "CATLIG"}:
            tipo_b = "Autoligado"
        else:
            tipo_b = "Convencional"
        result.append(build_entry(
            row.id, row.nombres, row.apellidos, row.historia_clinica,
            row.telefono, row.ortodoncia_activa, row.ortodoncia_observacion,
            row.primera_cita, row.ultima_cita, row.total_atenciones, tipo_b
        ))

    for mp in manual_pacs:
        if mp.id in seen_ids:
            continue
        agg = session.exec(
            select(
                func.min(Atencion.fecha),
                func.max(Atencion.fecha),
                func.count(Atencion.id)
            )
            .where(Atencion.paciente_id == mp.id)
            .where(Atencion.sucursal_id == user.sucursal_id)
        ).first()
        if agg and agg[0]:
            p_cita, u_cita, t_atn = agg[0], agg[1], agg[2]
        else:
            p_cita, u_cita, t_atn = mp.fecha_creacion, mp.fecha_creacion, 0
        result.append(build_entry(
            mp.id, mp.nombres, mp.apellidos, mp.historia_clinica,
            mp.telefono, mp.ortodoncia_activa, mp.ortodoncia_observacion,
            p_cita, u_cita, t_atn, "Manual"
        ))

    # Reordenar por ultima_cita ascendente (más ausentes primero)
    result.sort(key=lambda x: x["ultima_cita"])

    if estado_tratamiento == "activos":
        return [r for r in result if r["ortodoncia_activa"]]
    if estado_tratamiento == "inactivos":
        return [r for r in result if not r["ortodoncia_activa"]]

    return result


@app.get("/api/reportes/resumen-ingresos")
def get_resumen_ingresos(
    start_date: str,
    end_date: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo admin")

    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)

    # 1. Cargar atenciones del período con su fecha
    atenciones = session.exec(
        select(Atencion.id, Atencion.fecha)
        .where(Atencion.sucursal_id == user.sucursal_id)
        .where(Atencion.fecha >= start_dt)
        .where(Atencion.fecha < end_dt)
    ).all()
    atencion_fecha = {aid: str(afecha.date()) for aid, afecha in atenciones}
    atencion_ids = list(atencion_fecha.keys())

    # 2. Cargar detalles de tratamientos
    detalles = session.exec(
        select(AtencionDetalle.atencion_id, AtencionDetalle.precio_unitario, AtencionDetalle.cantidad)
        .where(AtencionDetalle.atencion_id.in_(atencion_ids))
    ).all() if atencion_ids else []

    # 3. Cargar pagos de tratamientos (excluye AB)
    pagos = session.exec(
        select(Pago.atencion_id, Pago.forma_pago, Pago.monto)
        .where(Pago.atencion_id.in_(atencion_ids))
        .where(Pago.forma_pago != 'AB')
    ).all() if atencion_ids else []

    # 4. Cargar abonos del período para esta sucursal (solo recargas directas)
    abonos_rows = session.exec(
        select(HistorialAbono)
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == user.sucursal_id)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha >= start_dt)
        .where(HistorialAbono.fecha < end_dt)
    ).all()
    abonos = [(h.fecha, h.metodo_pago, h.monto) for h in abonos_rows]

    # Construir mapa por día
    days = {}
    def get_day(k):
        if k not in days:
            days[k] = {"fecha": k, "total_trat": 0.0, "ef": 0.0, "tf": 0.0, "tc": 0.0, "ef_ab": 0.0, "tf_ab": 0.0, "tc_ab": 0.0}
        return days[k]

    for aid, precio, cantidad in detalles:
        dia = atencion_fecha.get(aid)
        if dia:
            get_day(dia)["total_trat"] += float(precio or 0) * int(cantidad or 1)

    for aid, forma, monto in pagos:
        dia = atencion_fecha.get(aid)
        if not dia:
            continue
        d = get_day(dia)
        m = float(monto or 0)
        if forma in ('EF', 'EFECTIVO'): d["ef"] += m
        elif forma in ('TR', 'TRANSFERENCIA'): d["tf"] += m
        elif forma in ('TC', 'TARJETA'): d["tc"] += m

    for afecha, forma, monto in abonos:
        dia = str(afecha.date()) if hasattr(afecha, 'date') else str(afecha)
        d = get_day(dia)
        m = float(monto or 0)
        fl = (forma or "").lower()
        if any(x in fl for x in ("efectivo", "cash")) or fl == "ef":
            d["ef_ab"] += m
        elif "transfer" in fl or fl == "tr":
            d["tf_ab"] += m
        elif any(x in fl for x in ("tarjeta", "card")) or fl == "tc":
            d["tc_ab"] += m

    por_dia = []
    for d in sorted(days.values(), key=lambda x: x["fecha"]):
        ef = round(d["ef"] + d["ef_ab"], 2)
        tf = round(d["tf"] + d["tf_ab"], 2)
        tc = round(d["tc"] + d["tc_ab"], 2)
        cobros_trat = round(d["ef"] + d["tf"] + d["tc"], 2)
        abonos = round(d["ef_ab"] + d["tf_ab"] + d["tc_ab"], 2)
        total_cobrado = round(cobros_trat + abonos, 2)
        por_dia.append({
            "fecha": d["fecha"],
            "total_trat": round(d["total_trat"], 2),
            "efectivo": ef,
            "transferencia": tf,
            "tarjeta": tc,
            "cobros_trat": cobros_trat,
            "abonos": abonos,
            "ab_ef": round(d["ef_ab"], 2),
            "ab_tf": round(d["tf_ab"], 2),
            "ab_tc": round(d["tc_ab"], 2),
            "total_cobrado": total_cobrado,
            "cxc": round(d["total_trat"] - cobros_trat, 2),
        })

    total_trat       = round(sum(d["total_trat"]    for d in por_dia), 2)
    efectivo         = round(sum(d["efectivo"]       for d in por_dia), 2)
    transferencia    = round(sum(d["transferencia"]  for d in por_dia), 2)
    tarjeta          = round(sum(d["tarjeta"]        for d in por_dia), 2)
    cobros_trat_tot  = round(sum(d["cobros_trat"]   for d in por_dia), 2)
    abonos_tot       = round(sum(d["abonos"]         for d in por_dia), 2)
    total_cobrado    = round(sum(d["total_cobrado"]  for d in por_dia), 2)
    cxc              = round(sum(d["cxc"]            for d in por_dia), 2)

    return {
        "total_trat": total_trat,
        "efectivo": efectivo,
        "transferencia": transferencia,
        "tarjeta": tarjeta,
        "total_cobrado": total_cobrado,
        "cxc": cxc,
        "cobros_tratamiento": cobros_trat_tot,
        "abonos_recibidos": abonos_tot,
        "por_dia": por_dia,
    }


@app.post("/api/pacientes/{paciente_id}/tratamientos")
def iniciar_tratamiento(paciente_id: int, tratamiento_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    # Check if already active
    existing = session.exec(select(TratamientoEnCurso).where(
        TratamientoEnCurso.paciente_id == paciente_id,
        TratamientoEnCurso.tratamiento_id == tratamiento_id,
        TratamientoEnCurso.activo == True
    )).first()
    
    if existing:
        raise HTTPException(status_code=400, detail="El paciente ya tiene este tratamiento activo")
        
    nuevo = TratamientoEnCurso(
        paciente_id=paciente_id,
        tratamiento_id=tratamiento_id,
        fecha_inicio=datetime.now(),
        activo=True
    )
    session.add(nuevo)
    session.commit()
    return {"message": "Tratamiento iniciado"}

@app.put("/api/pacientes/{paciente_id}/tratamientos/{tratamiento_id}/finalizar")
def finalizar_tratamiento(paciente_id: int, tratamiento_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    registro = session.exec(select(TratamientoEnCurso).where(
        TratamientoEnCurso.paciente_id == paciente_id,
        TratamientoEnCurso.tratamiento_id == tratamiento_id,
        TratamientoEnCurso.activo == True
    )).first()
    
    if not registro:
        raise HTTPException(status_code=404, detail="No hay tratamiento activo para finalizar")
        
    registro.activo = False
    registro.fecha_fin = datetime.now()
    session.add(registro)
    session.commit()
    return {"message": "Tratamiento finalizado"}

@app.get("/api/pacientes/{paciente_id}/tratamientos-activos")
def get_tratamientos_activos(paciente_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    registros = session.exec(select(TratamientoEnCurso).where(
        TratamientoEnCurso.paciente_id == paciente_id,
        TratamientoEnCurso.activo == True
    )).all()
    
    data = []
    for r in registros:
        data.append({
            "id": r.id,
            "tratamiento_id": r.tratamiento_id,
            "nombre": r.tratamiento.nombre if r.tratamiento else "Desconocido",
            "fecha_inicio": r.fecha_inicio
        })
    return data

class RecargaSchema(BaseModel):
    monto: float
    metodo_pago: str = "EFECTIVO" # EFECTIVO, TRANSFERENCIA, TARJETA
    concepto: Optional[str] = "Abono General"

@app.post("/api/pacientes/{paciente_id}/recargar")
def recargar_billetera(paciente_id: int, data: RecargaSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    check_periodo_abierto(session, datetime.now(), sucursal_id=user.sucursal_id)
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    
    if data.monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser positivo")
        
    paciente.saldo_favor += Decimal(data.monto)
    
    # Save the recharge in the specific HistorialAbono table
    historial = HistorialAbono(
        paciente_id=paciente.id,
        usuario_id=user.id if user else None,
        monto=Decimal(data.monto),
        metodo_pago=data.metodo_pago,
        concepto=data.concepto or "Abono General",
        fecha=datetime.now()
    )
    session.add(historial)

    session.add(paciente)
    session.commit()
    return {"message": "Recarga exitosa", "nuevo_saldo": paciente.saldo_favor}

@app.post("/api/pacientes/{paciente_id}/devolver_abono")
def devolver_billetera(paciente_id: int, data: RecargaSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    check_periodo_abierto(session, datetime.now(), sucursal_id=user.sucursal_id)
    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
    
    if data.monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser positivo")
        
    if Decimal(data.monto) > paciente.saldo_favor:
        raise HTTPException(status_code=400, detail="El monto de devolución no puede exceder el saldo a favor actual")

    paciente.saldo_favor -= Decimal(data.monto)
    
    historial = HistorialAbono(
        paciente_id=paciente.id,
        usuario_id=user.id if user else None,
        monto=-Decimal(data.monto),
        metodo_pago=data.metodo_pago,
        concepto=data.concepto or "Devolución de Abono",
        fecha=datetime.now()
    )
    session.add(historial)

    session.add(paciente)
    session.commit()
    return {"message": "Devolución exitosa", "nuevo_saldo": paciente.saldo_favor}

@app.get("/api/pacientes/{paciente_id}/estado-cuenta")
def get_paciente_estado_cuenta(
    paciente_id: int, 
    start_date: str = None,
    end_date: str = None,
    session: Session = Depends(get_session), 
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")

    paciente = session.get(Paciente, paciente_id)
    if not paciente:
        raise HTTPException(status_code=404, detail="Paciente no encontrado")
        
    if user.sucursal_id and paciente.sucursal_id != user.sucursal_id:
         raise HTTPException(status_code=403, detail="El paciente pertenece a otra sucursal")

    query_atenciones = select(Atencion).where(Atencion.paciente_id == paciente_id).options(
        selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento),
        selectinload(Atencion.pagos)
    )
    atenciones = session.exec(query_atenciones).all()

    query_abonos = select(HistorialAbono).where(HistorialAbono.paciente_id == paciente_id)
    abonos = session.exec(query_abonos).all()

    transactions = []

    # 1. Add Attentions (Cargos)
    for a in atenciones:
        total_valor = sum([d.total_calculado for d in a.detalles])
        tratamientos_str = ", ".join([d.tratamiento.nombre for d in a.detalles if d.tratamiento]) or "Consulta General"
        transactions.append({
            "id": f"cargo-{a.id}",
            "fecha": a.fecha,
            "tipo": "CARGO",
            "monto": float(total_valor),
            "metodo": "—",
            "concepto": f"Atención #{a.id} — Tratamientos: {tratamientos_str}",
            "atencion_id": a.id,
            "pagado": float(sum([p.monto for p in a.pagos])),
            "pendiente": float(total_valor - sum([p.monto for p in a.pagos]))
        })

        # 2. Add Payments
        for p in a.pagos:
            transactions.append({
                "id": f"pago-{p.id}",
                "fecha": p.fecha,
                "tipo": "PAGO",
                "monto": float(p.monto),
                "metodo": p.forma_pago,
                "concepto": f"Pago a Consulta #{a.id}" + (f" (ref: {p.referencia})" if p.referencia else ""),
                "atencion_id": a.id,
                "pagado": 0.0,
                "pendiente": 0.0
            })

    # 3. Add Abonos
    for ab in abonos:
        transactions.append({
            "id": f"abono-{ab.id}",
            "fecha": ab.fecha,
            "tipo": "ABONO_RECIBIDO",
            "monto": float(ab.monto),
            "metodo": ab.metodo_pago,
            "concepto": ab.concepto or "Abono / Carga a Billetera",
            "atencion_id": ab.atencion_id,
            "pagado": 0.0,
            "pendiente": 0.0
        })

    # Sort transactions chronologically (newest first)
    transactions.sort(key=lambda x: x["fecha"], reverse=True)

    # Date filtering
    if start_date:
        try:
            sd = datetime.strptime(start_date, "%Y-%m-%d")
            transactions = [t for t in transactions if t["fecha"] >= sd]
        except ValueError:
            pass
    if end_date:
        try:
            ed = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
            transactions = [t for t in transactions if t["fecha"] < ed]
        except ValueError:
            pass

    cxc_total = sum([a.total_atencion_valor - sum([p.monto for p in a.pagos]) for a in atenciones])
    
    return {
        "paciente": {
            "id": paciente.id,
            "nombre": f"{paciente.nombres} {paciente.apellidos}",
            "identificacion": paciente.numero_identificacion,
            "saldo_favor": float(paciente.saldo_favor),
            "cxc_total": float(max(Decimal("0.0"), cxc_total))
        },
        "transacciones": transactions
    }

@app.get("/recepcion/imprimir/{atencion_id}", response_class=HTMLResponse)
def view_imprimir_atencion(atencion_id: int):
    with open("static/imprimir.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/recepcion/editar/{atencion_id}", response_class=HTMLResponse)
def view_editar_atencion(atencion_id: int):
    with open("static/editar.html", "r", encoding="utf-8") as f:
        content = f.read()
    return HTMLResponse(content=content, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/recepcion", response_class=HTMLResponse)
def view_recepcion():
    with open("static/recepcion.html", "r", encoding="utf-8") as f:
        content = f.read()
    return HTMLResponse(content=content, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/")
def read_root():
    return {"message": "Sistema Clínica HD - FastAPI Backend Operativo", "docs": "/docs", "frontend": "/recepcion"}



RECEPCION_EDIT_HOURS = 24
GASTO_EDIT_HOURS = 24  # Horas permitidas para editar un gasto (recepcion)

def check_recepcion_time_limit(atencion: Atencion, user: User):
    """For recepcion users, blocks edits/deletes on atenciones older than RECEPCION_EDIT_HOURS."""
    if user.role == "recepcion":
        elapsed = datetime.now() - atencion.fecha
        if elapsed.total_seconds() > RECEPCION_EDIT_HOURS * 3600:
            raise HTTPException(
                status_code=403,
                detail=f"No puedes modificar esta atención. Han pasado más de {RECEPCION_EDIT_HOURS} horas desde su creación."
            )

# --- AUDITORIA HELPERS ---
def registrar_log(atencion_id: int, accion: str, descripcion: str, session: Session, user: User = None):
    log = AuditoriaAtencion(
        atencion_id=atencion_id,
        usuario_id=user.id if user else None,
        accion=accion,
        descripcion=descripcion,
        fecha=datetime.now()
    )
    session.add(log)

@app.get("/api/atenciones/{atencion_id}/historial")
def get_atencion_historial(atencion_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    logs = session.exec(
        select(AuditoriaAtencion)
        .where(AuditoriaAtencion.atencion_id == atencion_id)
        .order_by(AuditoriaAtencion.fecha.desc())
    ).all()
    
    return [
        {
            "id": l.id,
            "fecha": l.fecha,
            "accion": l.accion,
            "descripcion": l.descripcion,
            "usuario": l.usuario.username if l.usuario else "Sistema"
        } for l in logs
    ]

@app.get("/api/reportes/diario-sumario")
def get_daily_summary(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Returns total of direct wallet recharges for today.
    """
    today = datetime.now().date()
    today_start = datetime.combine(today, datetime.min.time())
    
    query = select(HistorialAbono).where(HistorialAbono.fecha >= today_start)
    if user.role != "admin" and user.sucursal_id:
        query = query.join(Paciente, HistorialAbono.paciente_id == Paciente.id).where(Paciente.sucursal_id == user.sucursal_id)

    logs = session.exec(query).all()
    
    total_directo = sum(float(l.monto) for l in logs)
            
    return {"recargas_directas": total_directo}


@app.get("/api/reportes/cuadre-diario")
def get_cuadre_diario(
    fecha: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="Usuario sin sucursal asignada")

    sucursal = session.get(Sucursal, user.sucursal_id)
    fondo_caja  = float(sucursal.fondo_caja)  if sucursal and sucursal.fondo_caja  else 0.0
    fondo_banco = float(sucursal.fondo_banco) if sucursal and sucursal.fondo_banco else 0.0

    today = datetime.now().date()
    if start_date:
        date_from = datetime.combine(datetime.strptime(start_date, "%Y-%m-%d").date(), datetime.min.time())
    elif fecha:
        date_from = datetime.combine(datetime.strptime(fecha, "%Y-%m-%d").date(), datetime.min.time())
    else:
        date_from = datetime.combine(today, datetime.min.time())

    if end_date:
        date_to = datetime.combine(datetime.strptime(end_date, "%Y-%m-%d").date(), datetime.max.time())
    elif fecha:
        date_to = datetime.combine(datetime.strptime(fecha, "%Y-%m-%d").date(), datetime.max.time())
    else:
        date_to = datetime.combine(today, datetime.max.time())

    # 1. Ingresos por Hoja de Cargo (Pagos realizados en estas fechas)
    pagos_bd = session.exec(
        select(Pago)
        .join(Atencion, Pago.atencion_id == Atencion.id)
        .where(Atencion.sucursal_id == user.sucursal_id)
        .where(Pago.fecha >= date_from)
        .where(Pago.fecha <= date_to)
        .options(selectinload(Pago.atencion).selectinload(Atencion.paciente))
        .order_by(Pago.fecha.asc())
    ).all()
    
    pagos_tratamientos = []
    # Normalizamos métodos para el frontend
    metodo_map = {"EF": "EFECTIVO", "TR": "TRANSFERENCIA", "TC": "TARJETA", "AB": "ABONO_USADO"}
    for p in pagos_bd:
        paciente = p.atencion.paciente if p.atencion and p.atencion.paciente else None
        
        # Detectar si el pago cobrado corresponde a una atención realizada en días anteriores (CxC)
        es_deuda_anterior = False
        fecha_atencion_str = None
        if p.atencion and p.atencion.fecha:
            fecha_atencion_str = p.atencion.fecha.strftime("%d/%m/%Y")
            if p.fecha and p.atencion.fecha.date() < p.fecha.date():
                es_deuda_anterior = True

        pagos_tratamientos.append({
            "id": p.id,
            "fecha": p.fecha.strftime("%Y-%m-%d %H:%M"),
            "paciente": f"{paciente.nombres} {paciente.apellidos}".strip() if paciente else "N/A",
            "historia_clinica": paciente.historia_clinica if paciente else "",
            "atencion_id": p.atencion_id,
            "atencion_fecha": fecha_atencion_str,
            "es_deuda_anterior": es_deuda_anterior,
            "metodo": metodo_map.get(p.forma_pago, p.forma_pago),
            "monto": float(p.monto)
        })

    # 2. Ingresos por Abonos (Dinero que entró a billetera directo)
    abonos_bd = session.exec(
        select(HistorialAbono)
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == user.sucursal_id)
        .where(HistorialAbono.atencion_id == None)
        .where(HistorialAbono.fecha >= date_from)
        .where(HistorialAbono.fecha <= date_to)
        .options(selectinload(HistorialAbono.paciente))
        .order_by(HistorialAbono.fecha.asc())
    ).all()
    
    abonos = []
    devoluciones = []
    for a in abonos_bd:
        monto = float(a.monto)
        item = {
            "id": a.id,
            "fecha": a.fecha.strftime("%Y-%m-%d %H:%M"),
            "paciente": f"{a.paciente.nombres} {a.paciente.apellidos}".strip() if a.paciente else "N/A",
            "historia_clinica": a.paciente.historia_clinica if a.paciente else "",
            "concepto": a.concepto or ("Devolución de Abono" if monto < 0 else "Abono General"),
            "metodo": (a.metodo_pago or "EFECTIVO").upper(),
            "monto": abs(monto)  # Siempre positivo; la categoría (ingreso/egreso) define el signo
        }
        if monto < 0:
            devoluciones.append(item)  # Va a sección Egresos
        else:
            abonos.append(item)        # Va a sección Ingresos

    # 3. Otros Ingresos y Egresos
    gastos_bd = session.exec(
        select(Gasto)
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where(Gasto.fecha >= date_from)
        .where(Gasto.fecha <= date_to)
        .options(selectinload(Gasto.usuario))
        .order_by(Gasto.fecha.asc())
    ).all()
    
    otros_ingresos = []
    egresos = []
    for g in gastos_bd:
        item = {
            "id": g.id,
            "fecha": g.fecha.strftime("%Y-%m-%d %H:%M"),
            "descripcion": g.descripcion,
            "categoria": g.categoria or "",
            "responsable": g.usuario.username if g.usuario else (g.responsable or "N/A"),
            "metodo": (g.metodo_pago or "EFECTIVO").upper(),
            "monto": float(g.monto)
        }
        if g.tipo == "INGRESO":
            otros_ingresos.append(item)
        else:
            egresos.append(item)

    return {
        "fondo_caja": fondo_caja,
        "fondo_banco": fondo_banco,
        "pagos_tratamientos": pagos_tratamientos,
        "abonos": abonos,
        "otros_ingresos": otros_ingresos,
        "devoluciones": devoluciones,
        "egresos": egresos
    }


@app.get("/api/reportes/cuadre-general")
def get_cuadre_general(
    anio: Optional[int] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="Usuario sin sucursal asignada")

    # 1. Definir rango de fechas si se especifica año
    date_from = None
    date_to = None
    if anio and anio > 0:
        date_from = datetime(anio, 1, 1, 0, 0, 0)
        date_to = datetime(anio, 12, 31, 23, 59, 59)

    # 2. Consultas directas filtradas por sucursal
    query_pagos = (
        select(Pago.forma_pago, Pago.monto, Pago.fecha)
        .join(Atencion, Pago.atencion_id == Atencion.id)
        .where(Atencion.sucursal_id == user.sucursal_id)
    )
    if date_from and date_to:
        query_pagos = query_pagos.where(Pago.fecha >= date_from, Pago.fecha <= date_to)

    query_abonos = (
        select(HistorialAbono.metodo_pago, HistorialAbono.monto, HistorialAbono.fecha)
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == user.sucursal_id)
        .where(HistorialAbono.atencion_id == None)
    )
    if date_from and date_to:
        query_abonos = query_abonos.where(HistorialAbono.fecha >= date_from, HistorialAbono.fecha <= date_to)

    query_gastos = (
        select(Gasto.metodo_pago, Gasto.monto, Gasto.tipo, Gasto.fecha)
        .where(Gasto.sucursal_id == user.sucursal_id)
    )
    if date_from and date_to:
        query_gastos = query_gastos.where(Gasto.fecha >= date_from, Gasto.fecha <= date_to)

    query_atenciones = (
        select(Atencion.fecha)
        .where(Atencion.sucursal_id == user.sucursal_id)
    )
    if date_from and date_to:
        query_atenciones = query_atenciones.where(Atencion.fecha >= date_from, Atencion.fecha <= date_to)

    pagos_list = session.exec(query_pagos).all()
    abonos_list = session.exec(query_abonos).all()
    gastos_list = session.exec(query_gastos).all()
    atenciones_list = session.exec(query_atenciones).all()

    # Identificar años disponibles
    all_dates = (
        [p[2] for p in pagos_list if p[2]] +
        [h[2] for h in abonos_list if h[2]] +
        [g[3] for g in gastos_list if g[3]] +
        [a for a in atenciones_list if a]
    )
    anios_disponibles = sorted(list(set(d.year for d in all_dates if d)), reverse=True)
    if not anios_disponibles:
        anios_disponibles = [datetime.now().year]

    nombres_meses = [
        "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
        "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
    ]

    meses_dict = {}

    def init_mes(key, a_num, m_num):
        return {
            "key": key,
            "anio": a_num,
            "mes_num": m_num,
            "nombre_mes": nombres_meses[m_num - 1],
            "etiqueta": f"{nombres_meses[m_num - 1]} {a_num}",
            "atenciones_count": 0,
            "ingreso_efectivo": 0.0,
            "ingreso_transferencia": 0.0,
            "ingreso_tarjeta": 0.0,
            "abono_usado": 0.0,
            "total_ingresos": 0.0,
            "gasto_efectivo": 0.0,
            "gasto_transferencia": 0.0,
            "gasto_tarjeta": 0.0,
            "total_gastos": 0.0,
            "saldo_efectivo": 0.0,       # Caja Física
            "saldo_transferencia": 0.0,  # Banco
            "saldo_tarjeta": 0.0,        # Tarjeta / Datafaz
            "saldo_total": 0.0           # Total Global
        }

    if anio and anio > 0:
        for m in range(1, 13):
            key = f"{anio}-{m:02d}"
            meses_dict[key] = init_mes(key, anio, m)

    # 1. Pagos de Atenciones
    for p_forma, p_monto, p_fecha in pagos_list:
        if not p_fecha:
            continue
        key = p_fecha.strftime("%Y-%m")
        if key not in meses_dict:
            meses_dict[key] = init_mes(key, p_fecha.year, p_fecha.month)
        m = meses_dict[key]
        forma = (p_forma or "").upper()
        monto = float(p_monto or 0)
        if forma == "EF":
            m["ingreso_efectivo"] += monto
        elif forma == "TR":
            m["ingreso_transferencia"] += monto
        elif forma == "TC":
            m["ingreso_tarjeta"] += monto
        elif forma == "AB":
            m["abono_usado"] += monto

    # 2. Recargas directas a Billetera
    for h_metodo, h_monto, h_fecha in abonos_list:
        if not h_fecha:
            continue
        key = h_fecha.strftime("%Y-%m")
        if key not in meses_dict:
            meses_dict[key] = init_mes(key, h_fecha.year, h_fecha.month)
        m = meses_dict[key]
        metodo = (h_metodo or "").upper()
        monto = float(h_monto or 0)
        if "EF" in metodo or "CASH" in metodo:
            m["ingreso_efectivo"] += monto
        elif "TRANS" in metodo or "TR" in metodo:
            m["ingreso_transferencia"] += monto
        elif "TARJ" in metodo or "TC" in metodo or "CARD" in metodo:
            m["ingreso_tarjeta"] += monto
        else:
            m["ingreso_efectivo"] += monto

    # 3. Gastos e Ingresos Extra
    for g_metodo, g_monto, g_tipo, g_fecha in gastos_list:
        if not g_fecha:
            continue
        key = g_fecha.strftime("%Y-%m")
        if key not in meses_dict:
            meses_dict[key] = init_mes(key, g_fecha.year, g_fecha.month)
        m = meses_dict[key]
        metodo = (g_metodo or "").upper()
        monto = float(g_monto or 0)
        tipo = (g_tipo or "EGRESO").upper()

        if tipo == "INGRESO":
            if "TRANS" in metodo or "TR" in metodo:
                m["ingreso_transferencia"] += monto
            elif "TARJ" in metodo or "TC" in metodo:
                m["ingreso_tarjeta"] += monto
            else:
                m["ingreso_efectivo"] += monto
        else:
            if "TRANS" in metodo or "TR" in metodo:
                m["gasto_transferencia"] += monto
            elif "TARJ" in metodo or "TC" in metodo:
                m["gasto_tarjeta"] += monto
            else:
                m["gasto_efectivo"] += monto

    # 4. Cantidad de atenciones
    for a_fecha in atenciones_list:
        if not a_fecha:
            continue
        key = a_fecha.strftime("%Y-%m")
        if key not in meses_dict:
            meses_dict[key] = init_mes(key, a_fecha.year, a_fecha.month)
        meses_dict[key]["atenciones_count"] += 1

    # 5. Calcular Saldos Finales por Mes y Totales Generales
    lista_meses = []
    totales_generales = {
        "atenciones_count": 0,
        "ingreso_efectivo": 0.0,
        "ingreso_transferencia": 0.0,
        "ingreso_tarjeta": 0.0,
        "abono_usado": 0.0,
        "total_ingresos": 0.0,
        "gasto_efectivo": 0.0,
        "gasto_transferencia": 0.0,
        "gasto_tarjeta": 0.0,
        "total_gastos": 0.0,
        "saldo_efectivo": 0.0,       # Total Caja Física
        "saldo_transferencia": 0.0,  # Total Banco
        "saldo_tarjeta": 0.0,        # Total Tarjeta / Datafaz
        "saldo_total": 0.0           # Total Global
    }

    for key in sorted(meses_dict.keys()):
        m = meses_dict[key]
        m["total_ingresos"] = m["ingreso_efectivo"] + m["ingreso_transferencia"] + m["ingreso_tarjeta"]
        m["total_gastos"] = m["gasto_efectivo"] + m["gasto_transferencia"] + m["gasto_tarjeta"]

        # Saldos netos mensuales = Ingresos - Gastos
        m["saldo_efectivo"] = m["ingreso_efectivo"] - m["gasto_efectivo"]
        m["saldo_transferencia"] = m["ingreso_transferencia"] - m["gasto_transferencia"]
        m["saldo_tarjeta"] = m["ingreso_tarjeta"] - m["gasto_tarjeta"]
        m["saldo_total"] = m["saldo_efectivo"] + m["saldo_transferencia"] + m["saldo_tarjeta"]

        # Acumular a totales generales
        totales_generales["atenciones_count"] += m["atenciones_count"]
        totales_generales["ingreso_efectivo"] += m["ingreso_efectivo"]
        totales_generales["ingreso_transferencia"] += m["ingreso_transferencia"]
        totales_generales["ingreso_tarjeta"] += m["ingreso_tarjeta"]
        totales_generales["abono_usado"] += m["abono_usado"]
        totales_generales["total_ingresos"] += m["total_ingresos"]
        totales_generales["gasto_efectivo"] += m["gasto_efectivo"]
        totales_generales["gasto_transferencia"] += m["gasto_transferencia"]
        totales_generales["gasto_tarjeta"] += m["gasto_tarjeta"]
        totales_generales["total_gastos"] += m["total_gastos"]
        totales_generales["saldo_efectivo"] += m["saldo_efectivo"]
        totales_generales["saldo_transferencia"] += m["saldo_transferencia"]
        totales_generales["saldo_tarjeta"] += m["saldo_tarjeta"]
        totales_generales["saldo_total"] += m["saldo_total"]

        # Redondear campos del mes
        for f in [
            "ingreso_efectivo", "ingreso_transferencia", "ingreso_tarjeta", "abono_usado", "total_ingresos",
            "gasto_efectivo", "gasto_transferencia", "gasto_tarjeta", "total_gastos",
            "saldo_efectivo", "saldo_transferencia", "saldo_tarjeta", "saldo_total"
        ]:
            m[f] = round(m[f], 2)

        lista_meses.append(m)

    for f in [
        "ingreso_efectivo", "ingreso_transferencia", "ingreso_tarjeta", "abono_usado", "total_ingresos",
        "gasto_efectivo", "gasto_transferencia", "gasto_tarjeta", "total_gastos",
        "saldo_efectivo", "saldo_transferencia", "saldo_tarjeta", "saldo_total"
    ]:
        totales_generales[f] = round(totales_generales[f], 2)

    return {
        "meses": lista_meses,
        "totales": totales_generales,
        "anios_disponibles": anios_disponibles,
        "anio_seleccionado": anio if anio else "TODOS"
    }


# --- GESTIÓN DE GASTOS (Módulo 30) ---

@app.post("/api/gastos")
def create_gasto(
    descripcion: str = Form(...),
    monto: Decimal = Form(...),
    metodo_pago: str = Form(...), # EFECTIVO, TRANSFERENCIA
    categoria: str = Form("GENERAL"),
    responsable: Optional[str] = Form(None),
    tipo: str = Form("EGRESO"), # EGRESO, INGRESO
    fecha: Optional[datetime] = Form(None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")
    
    fecha_gasto = fecha if fecha is not None else datetime.now()
    check_periodo_abierto(session, fecha_gasto, sucursal_id=user.sucursal_id)

    gasto = Gasto(
        descripcion=descripcion,
        monto=monto,
        metodo_pago=metodo_pago,
        categoria=categoria,
        responsable=user.username,
        tipo=tipo,
        fecha=fecha_gasto,
        sucursal_id=user.sucursal_id,
        usuario_id=user.id
    )
    session.add(gasto)
    session.commit()
    session.refresh(gasto)
    return gasto

@app.get("/api/gastos")
def list_gastos(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = None,
    categoria: Optional[str] = None,
    metodo_pago: Optional[str] = None,
    usuario_id: Optional[int] = None,
    tipo: Optional[str] = None,
    page: int = 1,
    size: int = 50,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    skip = (page - 1) * size
    if not user.sucursal_id:
        return []
    
    # Eager load 'usuario' to show who registered the expense
    query = (
        select(Gasto)
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where(Gasto.categoria != "RETIRO SOCIOS")
        .options(selectinload(Gasto.usuario))
        .order_by(Gasto.fecha.desc())
    )
    
    if start_date:
        query = query.where(Gasto.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query = query.where(Gasto.fecha < end_dt)
    
    if search:
        query = query.where(Gasto.descripcion.ilike(f"%{search}%"))
        
    if categoria:
        query = query.where(Gasto.categoria == categoria)
        
    if metodo_pago:
        query = query.where(Gasto.metodo_pago == metodo_pago)
        
    if usuario_id:
        query = query.where(Gasto.usuario_id == usuario_id)
        
    if tipo:
        query = query.where(Gasto.tipo == tipo)
        
    rows = session.exec(query.offset(skip).limit(size)).all()
    return [
        {
            "id": g.id,
            "fecha": g.fecha.isoformat() if g.fecha else None,
            "descripcion": g.descripcion,
            "monto": float(g.monto),
            "metodo_pago": g.metodo_pago,
            "categoria": g.categoria,
            "responsable": g.usuario.username if g.usuario else g.responsable,
            "sucursal_id": g.sucursal_id,
            "usuario_id": g.usuario_id,
            "socio_id": g.socio_id,
            "tipo": g.tipo,
            "usuario": {"id": g.usuario.id, "username": g.usuario.username} if g.usuario else None,
        }
        for g in rows
    ]

class GastoUpdateSchema(BaseModel):
    descripcion: Optional[str] = None
    monto: Optional[Decimal] = None
    metodo_pago: Optional[str] = None
    categoria: Optional[str] = None
    responsable: Optional[str] = None
    fecha: Optional[datetime] = None
    tipo: Optional[str] = None

@app.put("/api/gastos/{gasto_id}")
def update_gasto(
    gasto_id: int,
    data: GastoUpdateSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    gasto = session.get(Gasto, gasto_id)
    if not gasto:
        raise HTTPException(status_code=404, detail="Gasto no encontrado")

    check_periodo_abierto(session, gasto.fecha, sucursal_id=gasto.sucursal_id)
    if data.fecha is not None:
        check_periodo_abierto(session, data.fecha, sucursal_id=gasto.sucursal_id)

    # Verificar que el gasto pertenece a la misma sucursal
    if gasto.sucursal_id != user.sucursal_id:
        raise HTTPException(status_code=403, detail="No tienes permiso para editar este gasto")

    # BLOQUEO: recepcion solo puede editar dentro de GASTO_EDIT_HOURS horas desde el registro
    # El admin puede editar siempre (sin límite de tiempo)
    if user.role != "admin":
        if gasto.fecha:
            elapsed = datetime.now() - gasto.fecha
            if elapsed.total_seconds() > GASTO_EDIT_HOURS * 3600:
                raise HTTPException(
                    status_code=403,
                    detail=f"Este gasto ya no se puede editar. Solo se permiten cambios dentro de las primeras {GASTO_EDIT_HOURS} horas del registro."
                )

    # Aplicar cambios
    if data.descripcion is not None:
        gasto.descripcion = data.descripcion
    if data.monto is not None:
        gasto.monto = data.monto
    if data.metodo_pago is not None:
        gasto.metodo_pago = data.metodo_pago
    if data.categoria is not None:
        gasto.categoria = data.categoria
    if not gasto.responsable:
        gasto.responsable = user.username
    if data.fecha is not None:
        gasto.fecha = data.fecha
    if data.tipo is not None:
        gasto.tipo = data.tipo

    session.add(gasto)
    session.commit()
    session.refresh(gasto)
    return gasto

@app.delete("/api/gastos/{gasto_id}")
def delete_gasto(
    gasto_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Solo administradores pueden eliminar gastos")
    gasto = session.get(Gasto, gasto_id)
    if not gasto:
        raise HTTPException(status_code=404, detail="Gasto no encontrado")
    check_periodo_abierto(session, gasto.fecha, sucursal_id=gasto.sucursal_id)
    if gasto.sucursal_id != user.sucursal_id and user.role != "superadmin":
        raise HTTPException(status_code=403, detail="No tienes permiso para eliminar este gasto")

    # Si es un pago de comisiones de nómina, reactivar las comisiones asociadas a ese pago y empleado
    if gasto.categoria == "COMISIONES" and gasto.fecha:
        q_det = (
            select(AtencionDetalle)
            .join(Atencion, AtencionDetalle.atencion_id == Atencion.id)
            .where(Atencion.sucursal_id == gasto.sucursal_id)
            .where(AtencionDetalle.fecha_pago_comision == gasto.fecha)
        )
        desc_str = (gasto.descripcion or "").strip()
        if "Dr(a)." in desc_str:
            nombre_doc = desc_str.split("Dr(a).", 1)[1].strip().lower()
            doctores_all = session.exec(select(Doctor)).all()
            doc_match = next(
                (doc for doc in doctores_all if f"{doc.nombres} {doc.apellidos}".strip().lower() == nombre_doc),
                None
            )
            if doc_match:
                q_det = q_det.where(AtencionDetalle.doctor_id == doc_match.id)
        elif "Sec." in desc_str:
            nombre_sec = desc_str.split("Sec.", 1)[1].strip().lower()
            sec_match = session.exec(select(User).where(func.lower(User.username) == nombre_sec)).first()
            if sec_match:
                q_det = q_det.where(AtencionDetalle.vendedor_id == sec_match.id)

        detalles_pagados = session.exec(q_det.order_by(AtencionDetalle.id.desc())).all()
        por_revertir = float(gasto.monto)
        for d in detalles_pagados:
            if por_revertir <= 0.001:
                break
            pagado_actual = float(getattr(d, "comision_pagada_monto", 0.0) or 0.0)
            if pagado_actual <= 0:
                pagado_actual = float(d.comision_valor)
            rev = min(por_revertir, pagado_actual)
            nuevo_monto = round(max(0.0, pagado_actual - rev), 2)
            d.comision_pagada_monto = nuevo_monto
            d.comision_pagada = False
            if nuevo_monto <= 0.001:
                d.comision_pagada_monto = 0.0
                d.fecha_pago_comision = None
            session.add(d)
            por_revertir -= rev

    session.delete(gasto)
    session.commit()
    return {"message": "Gasto eliminado correctamente", "id": gasto_id}

@app.get("/api/gastos/balances")
def get_gastos_balances(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    """
    Calculates Strict Financial Balances:
    Caja Fija = Pagos(EF) + Recargas(EFECTIVO) - Gastos(EFECTIVO)
    Banco = Pagos(TR) + Recargas(TRANSFERENCIA) - Gastos(TRANSFERENCIA)
    Tarjeta = Pagos(TC) + Recargas(TARJETA)
    Billetera Aplicada = Pagos(AB)
    """
    if not user.sucursal_id:
         return {"efectivo": 0, "transferencia": 0, "tarjeta": 0, "abono_aplicado": 0}
    
    start_dt = None
    end_dt = None
    if start_date:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)

    # --- 1. INCOME FROM PAYMENTS (Atenciones) ---
    ingresos_query_select = (
        select(Pago.forma_pago, func.sum(Pago.monto))
        .join(Atencion)
        .where(Atencion.sucursal_id == user.sucursal_id)
    )
    if start_dt:
        ingresos_query_select = ingresos_query_select.where(Pago.fecha >= start_dt)
    if end_dt:
        ingresos_query_select = ingresos_query_select.where(Pago.fecha < end_dt)

    ingresos_query = session.exec(ingresos_query_select.group_by(Pago.forma_pago)).all()
    ingresos_crudos = {row[0]: float(row[1]) for row in ingresos_query}
    
    # Map to standard concepts
    ingresos = {
        "EFECTIVO": ingresos_crudos.get("EF", 0),
        "TRANSFERENCIA": ingresos_crudos.get("TR", 0),
        "TARJETA": ingresos_crudos.get("TC", 0),
        "ABONO_APLICADO": ingresos_crudos.get("AB", 0) # Internal movement
    }
    
    # --- 2. INCOME FROM WALLET RECHARGES (Recargas Directas) ---
    recargas_query_select = (
        select(HistorialAbono.metodo_pago, func.sum(HistorialAbono.monto))
        .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
        .where(Paciente.sucursal_id == user.sucursal_id)
        .where(HistorialAbono.atencion_id == None)
    )
    if start_dt:
        recargas_query_select = recargas_query_select.where(HistorialAbono.fecha >= start_dt)
    if end_dt:
        recargas_query_select = recargas_query_select.where(HistorialAbono.fecha < end_dt)

    recargas_query = session.exec(recargas_query_select.group_by(HistorialAbono.metodo_pago)).all()
    recargas = {}
    for row in recargas_query:
        method = (row[0] or "").upper()
        recargas[method] = recargas.get(method, 0.0) + float(row[1])

    # Add Recharges to gross income
    ingresos["EFECTIVO"] += recargas.get("EFECTIVO", 0)
    ingresos["TRANSFERENCIA"] += recargas.get("TRANSFERENCIA", 0)
    ingresos["TARJETA"] += recargas.get("TARJETA", 0)

    # --- 3. EXPENSES (Gastos) ---
    egresos_query_select = (
        select(Gasto.metodo_pago, func.sum(Gasto.monto))
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where((Gasto.tipo == "EGRESO") | (Gasto.tipo == None))
    )
    if start_dt:
        egresos_query_select = egresos_query_select.where(Gasto.fecha >= start_dt)
    if end_dt:
        egresos_query_select = egresos_query_select.where(Gasto.fecha < end_dt)

    egresos_query = session.exec(egresos_query_select.group_by(Gasto.metodo_pago)).all()
    egresos = {}
    for row in egresos_query:
        method = (row[0] or "").upper()
        egresos[method] = egresos.get(method, 0.0) + float(row[1])

    # --- 3.5. GENERAL INCOMES (Otros Ingresos) ---
    otros_ingresos_query_select = (
        select(Gasto.metodo_pago, func.sum(Gasto.monto))
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where(Gasto.tipo == "INGRESO")
    )
    if start_dt:
        otros_ingresos_query_select = otros_ingresos_query_select.where(Gasto.fecha >= start_dt)
    if end_dt:
        otros_ingresos_query_select = otros_ingresos_query_select.where(Gasto.fecha < end_dt)

    otros_ingresos_query = session.exec(otros_ingresos_query_select.group_by(Gasto.metodo_pago)).all()
    otros_ingresos = {}
    for row in otros_ingresos_query:
        method = (row[0] or "").upper()
        otros_ingresos[method] = otros_ingresos.get(method, 0.0) + float(row[1])

    # Add general incomes to gross income
    ingresos["EFECTIVO"] += otros_ingresos.get("EFECTIVO", 0)
    ingresos["TRANSFERENCIA"] += otros_ingresos.get("TRANSFERENCIA", 0)
    ingresos["TARJETA"] += otros_ingresos.get("TARJETA", 0)
    
    # --- 4. CALCULATE STRICT BALANCES ---
    balance_efectivo = ingresos["EFECTIVO"] - egresos.get("EFECTIVO", 0)
    balance_transferencia = ingresos["TRANSFERENCIA"] - egresos.get("TRANSFERENCIA", 0)
    balance_tarjeta = ingresos["TARJETA"] - egresos.get("TARJETA", 0)
    
    # Saldo de abonos pendiente/disponible en billeteras de pacientes de la sucursal
    saldo_abonos_query = select(func.sum(Paciente.saldo_favor)).where(Paciente.sucursal_id == user.sucursal_id).where(Paciente.saldo_favor > 0)
    saldo_abonos_val = session.exec(saldo_abonos_query).first()
    saldo_abonos_disponible = float(saldo_abonos_val or 0.0)

    # Saldo de abonos de pacientes vigente a la fecha de corte (end_date).
    # Se reconstruye hacia atrás desde el saldo actual de billeteras:
    # saldo_al_corte = saldo_actual - abonos/recargas posteriores al corte + consumos (AB) posteriores al corte
    saldo_abonos_al_corte = saldo_abonos_disponible
    if end_dt:
        total_billeteras = session.exec(
            select(func.sum(Paciente.saldo_favor)).where(Paciente.sucursal_id == user.sucursal_id)
        ).first()
        ha_posteriores = session.exec(
            select(func.sum(HistorialAbono.monto))
            .join(Paciente, HistorialAbono.paciente_id == Paciente.id)
            .where(Paciente.sucursal_id == user.sucursal_id)
            .where(HistorialAbono.fecha >= end_dt)
        ).first()
        ab_posteriores = session.exec(
            select(func.sum(Pago.monto))
            .join(Atencion)
            .where(Atencion.sucursal_id == user.sucursal_id)
            .where(Pago.forma_pago == "AB")
            .where(Pago.fecha >= end_dt)
        ).first()
        saldo_abonos_al_corte = max(
            0.0,
            float(total_billeteras or 0) - float(ha_posteriores or 0) + float(ab_posteriores or 0)
        )

    return {
        "efectivo": balance_efectivo,
        "transferencia": balance_transferencia,
        "tarjeta": balance_tarjeta,
        "abono_aplicado": ingresos["ABONO_APLICADO"],
        "saldo_abonos_disponible": saldo_abonos_disponible,
        "saldo_abonos_al_corte": round(saldo_abonos_al_corte, 2),
        "desglose_ingresos": ingresos,
        "desglose_egresos": egresos,
        "desglose_recargas": recargas
    }

# --- SISTEMA DE NÓMINA Y COMISIONES (Módulo 35) ---

def calcular_cascada_paciente(session: Session, pacientes_ids: set, sucursal_id: int = None, start_date: str = None, end_date: str = None, empleado_id: int = None, tipo_empleado: str = None, include_paid: bool = False):
    """
    Lógica Núcleo de la Cascada FIFO.
    Agrupa los pagos globales de cada paciente y los distribuye cronológicamente sobre sus tratamientos.
    """
    resultados = []
    if not pacientes_ids:
        return resultados

    start_dt = datetime.strptime(start_date, "%Y-%m-%d") if start_date else None
    end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1) if end_date else None

    all_atenciones = session.exec(
        select(Atencion)
        .where(Atencion.paciente_id.in_(list(pacientes_ids)))
        .options(
            selectinload(Atencion.pagos), 
            selectinload(Atencion.detalles).selectinload(AtencionDetalle.tratamiento)
        )
    ).all()

    atenciones_por_paciente = {}
    for a in all_atenciones:
        atenciones_por_paciente.setdefault(a.paciente_id, []).append(a)

    for pac_id, atenciones in atenciones_por_paciente.items():
        atenciones.sort(key=lambda a: a.fecha)
        pool_pagos = sum(float(p.monto) for a in atenciones for p in a.pagos)
        
        for atencion in atenciones:
            if not atencion.validado:
                continue
                
            detalles = sorted(atencion.detalles, key=lambda d: d.id)
            suma_calculada_detalles = sum(float(d.total_calculado) for d in detalles)
            
            total_atn = float(atencion.total_atencion_valor) if getattr(atencion, 'total_atencion_valor', None) else 0.0
            factor = (total_atn / suma_calculada_detalles) if suma_calculada_detalles > 0 else 1.0
            
            for detalle in detalles:
                costo_efectivo = float(detalle.total_calculado) * factor
                
                cobrado = min(pool_pagos, costo_efectivo)
                pool_pagos -= cobrado
                
                porcentaje_detalle = (cobrado / costo_efectivo) if costo_efectivo > 0 else 1.0
                
                comision_teorica = float(detalle.comision_valor)
                comision_real_total = comision_teorica * porcentaje_detalle
                raw_pagada = float(detalle.comision_pagada_monto) if getattr(detalle, 'comision_pagada_monto', None) else 0.0
                if raw_pagada <= 0.0 and getattr(detalle, 'comision_pagada', False):
                    comision_ya_pagada = comision_real_total
                else:
                    comision_ya_pagada = raw_pagada
                comision_pendiente = max(comision_real_total - comision_ya_pagada, 0.0)
                
                if include_paid or comision_pendiente > 0.01:
                    if sucursal_id and atencion.sucursal_id != sucursal_id:
                        continue
                    if start_dt and atencion.fecha < start_dt:
                        continue
                    if end_dt and atencion.fecha >= end_dt:
                        continue
                        
                    if empleado_id and tipo_empleado:
                        if tipo_empleado == 'Doctor' and detalle.doctor_id != empleado_id:
                            continue
                        if tipo_empleado == 'Secretaria' and detalle.vendedor_id != empleado_id:
                            continue
                            
                    resultados.append({
                        "detalle": detalle,
                        "comision_pendiente": comision_pendiente,
                        "comision_real_total": comision_real_total,
                        "comision_ya_pagada": comision_ya_pagada,
                        "porcentaje_pago_paciente": porcentaje_detalle,
                        "atencion": atencion
                    })
    return resultados

def get_cascada_pendientes_global(session: Session, sucursal_id: int = None, start_date: str = None, end_date: str = None, empleado_id: int = None, tipo_empleado: str = None):
    query_pendientes = select(AtencionDetalle).join(Atencion).where(Atencion.validado == True).where(AtencionDetalle.comision_pagada == False)
    if sucursal_id:
        query_pendientes = query_pendientes.where(Atencion.sucursal_id == sucursal_id)
        
    pendientes_crudos = session.exec(query_pendientes).all()
    if not pendientes_crudos:
        return []
        
    pacientes_ids = {p.atencion.paciente_id for p in pendientes_crudos if p.atencion}
    return calcular_cascada_paciente(session, pacientes_ids, sucursal_id, start_date, end_date, empleado_id, tipo_empleado)

@app.get("/api/nomina/pendientes")
def get_nomina_pendientes(start_date: str = None, end_date: str = None, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """
    Returns pending commissions iteratively via FIFO across all patient's attentions.
    """
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")
    
    doctores_pendientes = {}
    doc_query = select(Doctor).outerjoin(DoctorSucursal, Doctor.id == DoctorSucursal.doctor_id).where(Doctor.activo == True)
    if user.sucursal_id:
        doc_query = doc_query.where(
            or_(
                Doctor.sucursal_id == user.sucursal_id,
                Doctor.sucursal_id == None,
                DoctorSucursal.sucursal_id == user.sucursal_id
            )
        ).distinct()
    all_docs = session.exec(doc_query).all()
    
    for doc in all_docs:
        doctores_pendientes[doc.id] = {
            "id": doc.id,
            "nombre": f"{doc.nombres} {doc.apellidos}",
            "tipo": "Doctor",
            "comisiones_acumuladas": 0.0,
            "detalles": []
        }
    
    vendedores_pendientes = {}
    
    cascada_results = get_cascada_pendientes_global(session, user.sucursal_id, start_date, end_date)
    
    for res in cascada_results:
        d = res["detalle"]
        com_pen = res["comision_pendiente"]
        
        # Doc logic
        if d.doctor_id and d.doctor_id in doctores_pendientes:
            doctores_pendientes[d.doctor_id]["comisiones_acumuladas"] += com_pen
            doctores_pendientes[d.doctor_id]["detalles"].append({
                "detalle_id": d.id,
                "tratamiento": d.tratamiento.nombre if d.tratamiento else "Desconocido",
                "valor_tratamiento": float(d.total_calculado),
                "porcentaje": float(d.porcentaje_comision),
                "comision": round(com_pen, 2),
                "fecha": res["atencion"].fecha.isoformat(),
                "porcentaje_pago_real": res["porcentaje_pago_paciente"]
            })
            
        # Sec logic
        if d.vendedor_id:
            if d.vendedor_id not in vendedores_pendientes:
                vendedor_user = session.get(User, d.vendedor_id)
                vendedores_pendientes[d.vendedor_id] = {
                    "id": d.vendedor_id,
                    "nombre": vendedor_user.username if vendedor_user else "Usuario",
                    "tipo": "Secretaria/Ventas",
                    "comisiones_acumuladas": 0.0,
                    "detalles": []
                }
            vendedores_pendientes[d.vendedor_id]["comisiones_acumuladas"] += com_pen
            vendedores_pendientes[d.vendedor_id]["detalles"].append({
                "detalle_id": d.id,
                "tratamiento": d.tratamiento.nombre if d.tratamiento else "Venta",
                "valor_tratamiento": float(d.total_calculado),
                "porcentaje": float(d.porcentaje_comision),
                "comision": round(com_pen, 2),
                "fecha": res["atencion"].fecha.isoformat(),
                "porcentaje_pago_real": res["porcentaje_pago_paciente"]
            })
            
    return {
        "doctores": list(doctores_pendientes.values()),
        "vendedores": list(vendedores_pendientes.values())
    }

class PagoNominaSchema(BaseModel):
    empleado_id: int
    tipo_empleado: str # 'Doctor' or 'Secretaria'
    sueldo_base: float = 0.0
    comisiones: float = 0.0
    efectivo: float = 0.0
    transferencia: float = 0.0
    tarjeta: float = 0.0
    responsable: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    fecha: Optional[datetime] = None
    
@app.post("/api/nomina/pagar")
def pagar_nomina(data: PagoNominaSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")
        
    efectivo_val = Decimal(str(data.efectivo))
    transferencia_val = Decimal(str(data.transferencia))
    tarjeta_val = Decimal(str(data.tarjeta))
    total_entregado = efectivo_val + transferencia_val + tarjeta_val
    total_a_pagar = Decimal(str(data.sueldo_base)) + Decimal(str(data.comisiones))
    
    if total_a_pagar <= 0:
        raise HTTPException(status_code=400, detail="El total a pagar debe ser mayor a 0")
        
    if abs(total_entregado - total_a_pagar) > Decimal("0.02"):
        raise HTTPException(status_code=400, detail=f"La suma de métodos de pago debe ser igual al Total a Pagar (${total_a_pagar})")
        
    sucursal = session.get(Sucursal, user.sucursal_id)
    if not sucursal:
        raise HTTPException(status_code=400, detail="Sucursal no encontrada")
        
    balances = get_gastos_balances(session=session, user=user)
        
    if Decimal(str(balances["efectivo"])) < efectivo_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Efectivo. Disponible: ${balances['efectivo']}")
        
    if Decimal(str(balances["transferencia"])) < transferencia_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Bancos. Disponible: ${balances['transferencia']}")
        
    if Decimal(str(balances["tarjeta"])) < tarjeta_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Tarjeta. Disponible: ${balances['tarjeta']}")
        
    now = data.fecha if data.fecha is not None else datetime.now()
    check_periodo_abierto(session, now, sucursal_id=user.sucursal_id)
    empleado_nombre = "Empleado"
    
    if data.tipo_empleado == 'Doctor':
        doctor = session.get(Doctor, data.empleado_id)
        if doctor: empleado_nombre = f"Dr(a). {doctor.nombres} {doctor.apellidos}"
    elif data.tipo_empleado == 'Secretaria':
        secretaria = session.get(User, data.empleado_id)
        if secretaria: empleado_nombre = f"Sec. {secretaria.username}"

    # Extract pending details with proper FIFO mapping matching exactly what was visualized
    cascada_results = get_cascada_pendientes_global(
        session=session, 
        sucursal_id=user.sucursal_id, 
        start_date=data.start_date, 
        end_date=data.end_date,
        empleado_id=data.empleado_id,
        tipo_empleado=data.tipo_empleado
    )
    
    monto_a_repartir = float(data.comisiones)
    
    for res in cascada_results:
        d = res["detalle"]
        com_pen = res["comision_pendiente"]
        pct_pago = res["porcentaje_pago_paciente"]
        
        if monto_a_repartir <= 0.001:
            break
            
        pago_para_este_detalle = min(monto_a_repartir, com_pen)
        monto_a_repartir -= pago_para_este_detalle
        
        d.comision_pagada_monto = float(getattr(d, 'comision_pagada_monto', 0.0) or 0.0) + pago_para_este_detalle
        d.fecha_pago_comision = now
        
        # Treatment is fully paid by patient AND the clinic fully paid the doctor for the theoretical amount
        if pct_pago >= 0.99 and abs(float(d.comision_pagada_monto) - float(d.comision_valor)) < 0.02:
            d.comision_pagada = True
            
        session.add(d)
    
    # Create Gasto records split by concept (SUELDO FIJO / COMISIONES) and payment method.
    # Each payment method amount is split proportionally between both concepts.
    total_a_pagar_f = float(total_a_pagar)
    pct_sueldo = data.sueldo_base / total_a_pagar_f if total_a_pagar_f > 0 else 0.0
    pct_com    = data.comisiones  / total_a_pagar_f if total_a_pagar_f > 0 else 0.0

    desc_sueldo    = f"Sueldo Fijo: {empleado_nombre}"
    desc_comision  = f"Comisiones: {empleado_nombre}"

    def _registrar_split(metodo: str, monto_metodo: Decimal):
        if monto_metodo <= 0:
            return
        monto_f = float(monto_metodo)
        if data.sueldo_base > 0:
            monto_s = round(monto_f * pct_sueldo, 2)
            if monto_s > 0:
                session.add(Gasto(
                    fecha=now, descripcion=desc_sueldo,
                    monto=Decimal(str(monto_s)), metodo_pago=metodo,
                    categoria="SUELDO FIJO",
                    responsable=user.username,
                    sucursal_id=user.sucursal_id, usuario_id=user.id
                ))
        if data.comisiones > 0:
            monto_c = round(monto_f * pct_com, 2)
            if monto_c > 0:
                session.add(Gasto(
                    fecha=now, descripcion=desc_comision,
                    monto=Decimal(str(monto_c)), metodo_pago=metodo,
                    categoria="COMISIONES",
                    responsable=user.username,
                    sucursal_id=user.sucursal_id, usuario_id=user.id
                ))

    _registrar_split("EFECTIVO",      efectivo_val)
    _registrar_split("TRANSFERENCIA", transferencia_val)
    _registrar_split("TARJETA",       tarjeta_val)
        
    session.commit()
    
    return {"message": f"Nómina pagada exitosamente a {empleado_nombre}", "total_pagado": float(total_entregado)}

class DetalleSeleccionItem(BaseModel):
    detalle_id: int
    comision: float

class PagoNominaSeleccionSchema(BaseModel):
    empleado_id: int
    tipo_empleado: str  # 'Doctor' or 'Secretaria'
    detalles: List[DetalleSeleccionItem]
    efectivo: float = 0.0
    transferencia: float = 0.0
    tarjeta: float = 0.0
    responsable: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    fecha: Optional[datetime] = None

@app.post("/api/nomina/pagar-seleccion")
def pagar_nomina_seleccion(data: PagoNominaSeleccionSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")
    if not data.detalles:
        raise HTTPException(status_code=400, detail="No se seleccionaron tratamientos")

    efectivo_val = Decimal(str(data.efectivo))
    transferencia_val = Decimal(str(data.transferencia))
    tarjeta_val = Decimal(str(data.tarjeta))
    total_entregado = efectivo_val + transferencia_val + tarjeta_val
    total_seleccion = Decimal(str(round(sum(item.comision for item in data.detalles), 2)))

    if total_seleccion <= 0:
        raise HTTPException(status_code=400, detail="El total a pagar debe ser mayor a 0")
    if abs(total_entregado - total_seleccion) > Decimal("0.05"):
        raise HTTPException(status_code=400, detail=f"La suma de métodos (${total_entregado}) no coincide con el total seleccionado (${total_seleccion})")

    balances = get_gastos_balances(session=session, user=user)
    if Decimal(str(balances["efectivo"])) < efectivo_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Efectivo. Disponible: ${balances['efectivo']}")
    if Decimal(str(balances["transferencia"])) < transferencia_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Bancos. Disponible: ${balances['transferencia']}")
    if Decimal(str(balances["tarjeta"])) < tarjeta_val:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Tarjeta. Disponible: ${balances['tarjeta']}")

    now = data.fecha if data.fecha is not None else datetime.now()
    check_periodo_abierto(session, now, sucursal_id=user.sucursal_id)
    empleado_nombre = "Empleado"
    if data.tipo_empleado == 'Doctor':
        doctor = session.get(Doctor, data.empleado_id)
        if doctor: empleado_nombre = f"Dr(a). {doctor.nombres} {doctor.apellidos}"
    elif data.tipo_empleado == 'Secretaria':
        sec = session.get(User, data.empleado_id)
        if sec: empleado_nombre = f"Sec. {sec.username}"

    # Fetch cascada to get current state (porcentaje_pago_paciente, comision_pendiente per detalle)
    cascada_results = get_cascada_pendientes_global(
        session=session,
        sucursal_id=user.sucursal_id,
        empleado_id=data.empleado_id,
        tipo_empleado=data.tipo_empleado
    )
    cascada_by_id = {res["detalle"].id: res for res in cascada_results}

    for item in data.detalles:
        if item.detalle_id not in cascada_by_id:
            raise HTTPException(status_code=400, detail=f"El tratamiento ID {item.detalle_id} no está pendiente o no existe")
        res = cascada_by_id[item.detalle_id]
        d = res["detalle"]
        com_pen = res["comision_pendiente"]
        pct_pago = res["porcentaje_pago_paciente"]

        pago = min(item.comision, com_pen)
        d.comision_pagada_monto = float(getattr(d, 'comision_pagada_monto', 0.0) or 0.0) + pago
        d.fecha_pago_comision = now
        if pct_pago >= 0.99 and abs(float(d.comision_pagada_monto) - float(d.comision_valor)) < 0.02:
            d.comision_pagada = True
        session.add(d)

    desc_comision = f"Comisiones: {empleado_nombre}"
    def _reg(metodo: str, monto: Decimal):
        if monto > 0:
            session.add(Gasto(
                fecha=now, descripcion=desc_comision,
                monto=monto, metodo_pago=metodo,
                categoria="COMISIONES",
                responsable=user.username,
                sucursal_id=user.sucursal_id, usuario_id=user.id
            ))
    _reg("EFECTIVO", efectivo_val)
    _reg("TRANSFERENCIA", transferencia_val)
    _reg("TARJETA", tarjeta_val)

    session.commit()
    return {"message": f"{len(data.detalles)} tratamiento(s) pagado(s) a {empleado_nombre}", "total_pagado": float(total_entregado)}

@app.get("/api/nomina/socios")
def list_socios(session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
    from sqlmodel import or_
    query = select(Socio).where(Socio.activo == True)
    if user.sucursal_id:
        query = query.where(or_(Socio.sucursal_id == user.sucursal_id, Socio.sucursal_id == None))
    socios = session.exec(query.order_by(Socio.nombre)).all()
    return [{"id": s.id, "nombre": s.nombre, "porcentaje_base": float(s.porcentaje_base)} for s in socios]

class RetiroSociosSchema(BaseModel):
    monto: float
    metodo_pago: str # 'EFECTIVO' or 'TRANSFERENCIA'
    descripcion: str
    responsable: Optional[str] = None
    socio_id: int
    fecha: Optional[datetime] = None

@app.post("/api/nomina/retiro-socios")
def retiro_socios(data: RetiroSociosSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """ Endpoint for admins to withdraw net profits """
    if user.role not in ("admin", "recepcion"):
         raise HTTPException(status_code=403, detail="Solo los administradores y recepcionistas pueden registrar retiros de socios")
         
    if not user.sucursal_id:
         raise HTTPException(status_code=400, detail="Sin sucursal asignada")
         
    if data.monto <= 0:
         raise HTTPException(status_code=400, detail="El monto debe ser positivo")
         
    sucursal = session.get(Sucursal, user.sucursal_id)
    if not sucursal:
        raise HTTPException(status_code=400, detail="Sucursal no encontrada")
        
    socio = session.get(Socio, data.socio_id)
    if not socio or not socio.activo:
        raise HTTPException(status_code=400, detail="Socio no encontrado o inactivo")
        
    balances = get_gastos_balances(session=session, user=user)
    monto_dec = Decimal(str(data.monto))
    
    if data.metodo_pago == "EFECTIVO" and Decimal(str(balances["efectivo"])) < monto_dec:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Efectivo. Disponible: ${balances['efectivo']}")
        
    if data.metodo_pago == "TRANSFERENCIA" and Decimal(str(balances["transferencia"])) < monto_dec:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Bancos. Disponible: ${balances['transferencia']}")
        
    if data.metodo_pago == "TARJETA" and Decimal(str(balances["tarjeta"])) < monto_dec:
        raise HTTPException(status_code=400, detail=f"Fondos insuficientes en Tarjeta. Disponible: ${balances['tarjeta']}")
         
    fecha_retiro = data.fecha if data.fecha is not None else datetime.now()
    check_periodo_abierto(session, fecha_retiro, sucursal_id=user.sucursal_id)
    gasto = Gasto(
        fecha=fecha_retiro,
        descripcion=data.descripcion.strip() or "Retiro de Socio",
        monto=Decimal(data.monto),
        metodo_pago=data.metodo_pago,
        categoria="RETIRO SOCIOS",
        responsable=user.username,
        sucursal_id=user.sucursal_id,
        usuario_id=user.id,
        socio_id=data.socio_id
    )
    session.add(gasto)
    session.commit()
    return {"message": "Retiro registrado exitosamente como Gasto"}

@app.get("/api/nomina/retiros-historial")
def list_retiros_socios(
    socio_id: Optional[int] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin", "recepcion"]:
        raise HTTPException(status_code=403, detail="No tiene permisos")
    if not user.sucursal_id:
        return []
    
    query = (
        select(Gasto)
        .where(Gasto.sucursal_id == user.sucursal_id)
        .where(Gasto.categoria == "RETIRO SOCIOS")
        .options(selectinload(Gasto.socio), selectinload(Gasto.usuario))
        .order_by(Gasto.fecha.desc())
    )
    
    if socio_id:
        query = query.where(Gasto.socio_id == socio_id)
    if start_date:
        query = query.where(Gasto.fecha >= datetime.strptime(start_date, "%Y-%m-%d"))
    if end_date:
        end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
        query = query.where(Gasto.fecha < end_dt)
        
    retiros = session.exec(query).all()
    return [{
        "id": r.id,
        "fecha": r.fecha.isoformat(),
        "descripcion": r.descripcion,
        "monto": float(r.monto),
        "metodo_pago": r.metodo_pago,
        "responsable": r.usuario.username if r.usuario else r.responsable,
        "socio": {
            "id": r.socio.id,
            "nombre": r.socio.nombre
        } if r.socio else None,
        "usuario": r.usuario.username if r.usuario else None
    } for r in retiros]

@app.delete("/api/nomina/retiro-socios/{gasto_id}")
def delete_retiro_socio(
    gasto_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ["admin"]:
        raise HTTPException(status_code=403, detail="Solo los administradores pueden eliminar retiros de socios")
    
    gasto = session.get(Gasto, gasto_id)
    if not gasto or gasto.categoria != "RETIRO SOCIOS" or gasto.sucursal_id != user.sucursal_id:
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
        
    check_periodo_abierto(session, gasto.fecha, sucursal_id=gasto.sucursal_id)
    session.delete(gasto)
    session.commit()
    return {"message": "Retiro eliminado exitosamente"}

class TransferenciaInternaSchema(BaseModel):
    desde: str
    hacia: str
    monto: float
    descripcion: str
    responsable: Optional[str] = None
    fecha: Optional[str] = None

@app.post("/api/gastos/transferencia")
def internal_transfer(data: TransferenciaInternaSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    """ Moves funds between methods by creating two mirrored expense entries """
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="Sin sucursal asignada")
    
    if data.desde == data.hacia:
        raise HTTPException(status_code=400, detail="Origen y destino no pueden ser iguales")
    
    if data.monto <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser positivo")

    fecha_dt = datetime.now()
    if data.fecha:
        try:
            fecha_dt = datetime.fromisoformat(data.fecha)
        except Exception:
            try:
                fecha_dt = datetime.strptime(data.fecha, "%Y-%m-%d")
            except Exception:
                pass

    check_periodo_abierto(session, fecha_dt, sucursal_id=user.sucursal_id)

    # 1. Negative entry (Income for the destination)
    # Since balances = Income - Expenses, a negative expense is an Income.
    entry_to = Gasto(
        fecha=fecha_dt,
        descripcion=f"RECEPCIÓN TRANSFERENCIA: {data.descripcion}",
        monto=Decimal(-data.monto),
        metodo_pago=data.hacia,
        categoria="TRANSFERENCIA INTERNA",
        responsable=user.username,
        sucursal_id=user.sucursal_id,
        usuario_id=user.id
    )
    
    # 2. Positive entry (Expense for the origin)
    entry_from = Gasto(
        fecha=fecha_dt,
        descripcion=f"SALIDA TRANSFERENCIA: {data.descripcion}",
        monto=Decimal(data.monto),
        metodo_pago=data.desde,
        categoria="TRANSFERENCIA INTERNA",
        responsable=user.username,
        sucursal_id=user.sucursal_id,
        usuario_id=user.id
    )

    session.add(entry_to)
    session.add(entry_from)
    session.commit()
    
    return {"message": "Transferencia realizada con éxito"}

# --- FIN SISTEMA DE NÓMINA ---

@app.get("/api/atenciones/historial/global")
def get_global_historial(page: int = 1, size: int = 50, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    try:
        skip = (page - 1) * size
        query = (
            select(AuditoriaAtencion)
            .join(Atencion, AuditoriaAtencion.atencion_id == Atencion.id)
            .order_by(AuditoriaAtencion.fecha.desc())
        )
        if user.sucursal_id:
            query = query.where(Atencion.sucursal_id == user.sucursal_id)
        logs = session.exec(query.offset(skip).limit(size)).all()
        
        return [
            {
                "id": l.id,
                "fecha": l.fecha,
                "atencion_id": l.atencion_id,
                "paciente_nombre": f"{l.atencion.paciente.nombres} {l.atencion.paciente.apellidos}" if l.atencion and l.atencion.paciente else "N/A",
                "accion": l.accion,
                "descripcion": l.descripcion,
                "usuario": l.usuario.username if l.usuario else "Sistema"
            } for l in logs
        ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/recepcion/historial", response_class=HTMLResponse)
def view_historial():
    with open("static/historial.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/api/secret/patch-db")
def secret_patch_db(session: Session = Depends(get_session)):
    from sqlalchemy import text
    try:
        session.execute(text("ALTER TABLE paciente ADD COLUMN sucursal_id INTEGER REFERENCES sucursal (id);"))
        session.commit()
    except Exception:
        session.rollback()

    target_name = "Healthy Dental La Magdalena Sur"
    sucursal = session.exec(select(Sucursal).where(Sucursal.nombre == target_name)).first()
    if not sucursal:
        sucursal = Sucursal(nombre=target_name, direccion="Sur")
        session.add(sucursal)
        session.commit()
        session.refresh(sucursal)

    pacientes = session.exec(select(Paciente)).all()
    count = 0
    for p in pacientes:
        if not p.sucursal_id:
            p.sucursal_id = sucursal.id
        suc = session.get(Sucursal, p.sucursal_id)
        prefix = suc.nombre[:3].upper().strip() if suc and len(suc.nombre) >= 3 else "GEN"
        expected_hc = f"HC-{prefix}-{p.id:04d}"
        if p.historia_clinica != expected_hc:
            p.historia_clinica = expected_hc
            count += 1
        session.add(p)
    if count > 0:
        session.commit()
        
    return {"status": "ok", "patched_pacientes": count, "sucursal_id": sucursal.id}





# --- CALENDAR ENDPOINTS (PHASE 1) ---

class CitaCreateSchema(BaseModel):
    fecha_hora_inicio: datetime
    fecha_hora_fin: datetime
    paciente_id: Optional[int] = None
    doctor_id: int
    motivo: Optional[str] = None
    estado: Optional[str] = "PENDIENTE"

class CitaUpdateSchema(BaseModel):
    fecha_hora_inicio: Optional[datetime] = None
    fecha_hora_fin: Optional[datetime] = None
    paciente_id: Optional[int] = None
    doctor_id: Optional[int] = None
    motivo: Optional[str] = None
    estado: Optional[str] = None

@app.post("/api/calendario/citas")
def create_cita(data: CitaCreateSchema, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion", "doctor"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="El usuario no tiene una sucursal asignada")
        
    doctor = session.get(Doctor, data.doctor_id)
    if not doctor or not doctor.activo:
        raise HTTPException(status_code=400, detail="Doctor no encontrado o inactivo")
        
    if data.paciente_id:
        paciente = session.get(Paciente, data.paciente_id)
        if not paciente or not paciente.activo:
            raise HTTPException(status_code=400, detail="Paciente no encontrado o inactivo")
            
    if data.fecha_hora_inicio >= data.fecha_hora_fin:
        raise HTTPException(status_code=400, detail="La fecha de inicio debe ser anterior a la de fin")
        
    # Validar solapamientos
    overlaps = session.exec(
        select(Cita)
        .where(Cita.doctor_id == data.doctor_id)
        .where(Cita.estado != "CANCELADA")
        .where(Cita.fecha_hora_inicio < data.fecha_hora_fin)
        .where(Cita.fecha_hora_fin > data.fecha_hora_inicio)
    ).all()
    
    max_simultaneas = doctor.max_citas_simultaneas if hasattr(doctor, 'max_citas_simultaneas') else 2
    if len(overlaps) >= max_simultaneas:
        raise HTTPException(
            status_code=400,
            detail=f"El doctor ya tiene el límite de {max_simultaneas} citas simultáneas programadas en ese horario"
        )
        
    cita = Cita(
        fecha_hora_inicio=data.fecha_hora_inicio,
        fecha_hora_fin=data.fecha_hora_fin,
        paciente_id=data.paciente_id,
        doctor_id=data.doctor_id,
        sucursal_id=user.sucursal_id,
        motivo=data.motivo,
        estado=data.estado or "PENDIENTE"
    )
    session.add(cita)
    session.commit()
    session.refresh(cita)
    
    return {"message": "Cita creada con éxito", "cita_id": cita.id}

@app.get("/api/calendario/citas")
def list_citas(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    doctor_id: Optional[int] = Query(None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion", "doctor"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
    if not user.sucursal_id:
        return []
        
    query = (
        select(Cita)
        .where(Cita.sucursal_id == user.sucursal_id)
        .options(selectinload(Cita.paciente), selectinload(Cita.doctor))
    )
    
    if doctor_id:
        query = query.where(Cita.doctor_id == doctor_id)
        
    if start_date:
        try:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
            query = query.where(Cita.fecha_hora_inicio >= start_dt)
        except ValueError:
            pass
            
    if end_date:
        try:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
            query = query.where(Cita.fecha_hora_inicio < end_dt)
        except ValueError:
            pass
            
    citas = session.exec(query).all()
    
    return [{
        "id": c.id,
        "fecha_hora_inicio": c.fecha_hora_inicio.isoformat(),
        "fecha_hora_fin": c.fecha_hora_fin.isoformat(),
        "motivo": c.motivo,
        "estado": c.estado,
        "paciente": {
            "id": c.paciente.id,
            "nombres": c.paciente.nombres,
            "apellidos": c.paciente.apellidos,
            "telefono": c.paciente.telefono,
            "historia_clinica": c.paciente.historia_clinica
        } if c.paciente else None,
        "doctor": {
            "id": c.doctor.id,
            "nombres": c.doctor.nombres,
            "apellidos": c.doctor.apellidos
        } if c.doctor else None
    } for c in citas]

@app.put("/api/calendario/citas/{cita_id}")
def update_cita(
    cita_id: int,
    data: CitaUpdateSchema,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion", "doctor"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
        
    cita = session.get(Cita, cita_id)
    if not cita or cita.sucursal_id != user.sucursal_id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
        
    if data.doctor_id is not None:
        doctor = session.get(Doctor, data.doctor_id)
        if not doctor or not doctor.activo:
            raise HTTPException(status_code=400, detail="Doctor no encontrado o inactivo")
        cita.doctor_id = data.doctor_id
        
    if data.paciente_id is not None:
        paciente = session.get(Paciente, data.paciente_id)
        if not paciente or not paciente.activo:
            raise HTTPException(status_code=400, detail="Paciente no encontrado o inactivo")
        cita.paciente_id = data.paciente_id
        
    if data.fecha_hora_inicio is not None:
        cita.fecha_hora_inicio = data.fecha_hora_inicio
    if data.fecha_hora_fin is not None:
        cita.fecha_hora_fin = data.fecha_hora_fin
        
    if cita.fecha_hora_inicio >= cita.fecha_hora_fin:
        raise HTTPException(status_code=400, detail="La fecha de inicio debe ser anterior a la de fin")
        
    # Validar solapamientos (excluyendo la misma cita)
    overlaps = session.exec(
        select(Cita)
        .where(Cita.doctor_id == cita.doctor_id)
        .where(Cita.id != cita.id)
        .where(Cita.estado != "CANCELADA")
        .where(Cita.fecha_hora_inicio < cita.fecha_hora_fin)
        .where(Cita.fecha_hora_fin > cita.fecha_hora_inicio)
    ).all()
    
    # Obtener el doctor para verificar su limite
    doctor_obj = session.get(Doctor, cita.doctor_id)
    max_simultaneas = doctor_obj.max_citas_simultaneas if doctor_obj and hasattr(doctor_obj, 'max_citas_simultaneas') else 2
    if len(overlaps) >= max_simultaneas:
        raise HTTPException(
            status_code=400,
            detail=f"El doctor ya tiene el límite de {max_simultaneas} citas simultáneas programadas en ese horario"
        )
        
    if data.motivo is not None:
        cita.motivo = data.motivo
    if data.estado is not None:
        cita.estado = data.estado
        
    session.add(cita)
    session.commit()
    return {"message": "Cita actualizada con éxito"}

@app.delete("/api/calendario/citas/{cita_id}")
def delete_cita(
    cita_id: int,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion", "doctor"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
        
    cita = session.get(Cita, cita_id)
    if not cita or cita.sucursal_id != user.sucursal_id:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
        
    session.delete(cita)
    session.commit()
    return {"message": "Cita eliminada con éxito"}

@app.get("/api/calendario/disponibilidad")
def get_disponibilidad(
    doctor_id: int,
    fecha: str,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion", "doctor"):
        raise HTTPException(status_code=403, detail="No tiene permisos")
    try:
        dt = datetime.strptime(fecha, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido. Usar YYYY-MM-DD")
        
    start_day = datetime(dt.year, dt.month, dt.day, 0, 0, 0)
    end_day = datetime(dt.year, dt.month, dt.day, 23, 59, 59)
    
    citas = session.exec(
        select(Cita)
        .where(Cita.doctor_id == doctor_id)
        .where(Cita.estado != "CANCELADA")
        .where(Cita.fecha_hora_inicio >= start_day)
        .where(Cita.fecha_hora_inicio <= end_day)
    ).all()
    
    return [{"inicio": c.fecha_hora_inicio.isoformat(), "fin": c.fecha_hora_fin.isoformat(), "paciente": f"{c.paciente.nombres} {c.paciente.apellidos}" if c.paciente else "S/N"} for c in citas]


# --- CERTIFICADOS MÉDICOS IESS HELPER & ENDPOINTS ---

import io
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

def build_certificado_excel_workbook(data: dict) -> io.BytesIO:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Certificado Medico IESS"
    
    ws.views.sheetView[0].showGridLines = True
    
    font_title = Font(name="Calibri", size=14, bold=True, color="1F2937")
    font_subtitle = Font(name="Calibri", size=12, bold=True, color="1F2937")
    font_bold = Font(name="Calibri", size=10, bold=True)
    font_regular = Font(name="Calibri", size=10)
    font_small = Font(name="Calibri", size=9, italic=True)
    
    header_fill = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
    section_fill = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")
    
    thin_border_side = Side(style='thin', color='9CA3AF')
    thin_border = Border(left=thin_border_side, right=thin_border_side, top=thin_border_side, bottom=thin_border_side)
    
    ws.column_dimensions['A'].width = 16
    ws.column_dimensions['B'].width = 42
    ws.column_dimensions['C'].width = 16
    ws.column_dimensions['D'].width = 28
    
    ws.merge_cells('A1:D1')
    ws['A1'] = "HEALTHY DENTAL"
    ws['A1'].font = Font(name="Calibri", size=16, bold=True, color="0F766E")
    ws['A1'].alignment = Alignment(horizontal="center", vertical="center")
    
    ws.merge_cells('A2:D2')
    ws['A2'] = "CLÍNICA DE ESPECIALIDADES ODONTOLÓGICAS"
    ws['A2'].font = font_title
    ws['A2'].alignment = Alignment(horizontal="center", vertical="center")
    
    ws.merge_cells('A3:D3')
    ws['A3'] = "CERTIFICADO ODONTOLÓGICO / MÉDICO IESS"
    ws['A3'].font = font_subtitle
    ws['A3'].alignment = Alignment(horizontal="center", vertical="center")
    
    ws.merge_cells('A4:D4')
    ws['A4'] = 'El suscrito Profesional del Centro de Odontología "HEALTHY DENTAL".'
    ws['A4'].font = font_small
    ws['A4'].alignment = Alignment(horizontal="center", vertical="center")
    
    ws['A6'] = "Fecha de emisión:"
    ws['A6'].font = font_bold
    ws['A6'].fill = header_fill
    ws['A6'].border = thin_border
    
    ws.merge_cells('B6:D6')
    ws['B6'] = data.get("fecha_emision", "")
    ws['B6'].font = font_regular
    ws['B6'].alignment = Alignment(horizontal="center")
    for col in ['B', 'C', 'D']:
        ws[f'{col}6'].border = thin_border
        
    ws.merge_cells('A8:D8')
    ws['A8'] = "DATOS DEL PACIENTE"
    ws['A8'].font = font_bold
    ws['A8'].fill = section_fill
    ws['A8'].alignment = Alignment(horizontal="center")
    for col in ['A', 'B', 'C', 'D']:
        ws[f'{col}8'].border = thin_border
        
    paciente_rows = [
        ("Nombre:", data.get("paciente_nombre", ""), "Cédula:", data.get("paciente_cedula", "")),
        ("Edad:", str(data.get("paciente_edad", "")), "Historia Clínica:", data.get("paciente_historia_clinica", "")),
        ("Domicilio:", data.get("paciente_domicilio", ""), "Provincia:", data.get("paciente_provincia", "")),
        ("Cantón:", data.get("paciente_canton", ""), "Teléfono:", data.get("paciente_telefono", ""))
    ]
    
    curr_row = 9
    for label1, val1, label2, val2 in paciente_rows:
        ws[f'A{curr_row}'] = label1
        ws[f'A{curr_row}'].font = font_bold
        ws[f'A{curr_row}'].border = thin_border
        ws[f'A{curr_row}'].fill = header_fill
        
        ws[f'B{curr_row}'] = val1
        ws[f'B{curr_row}'].font = font_regular
        ws[f'B{curr_row}'].border = thin_border
        
        ws[f'C{curr_row}'] = label2
        ws[f'C{curr_row}'].font = font_bold
        ws[f'C{curr_row}'].border = thin_border
        ws[f'C{curr_row}'].fill = header_fill
        
        ws[f'D{curr_row}'] = val2
        ws[f'D{curr_row}'].font = font_regular
        ws[f'D{curr_row}'].border = thin_border
        curr_row += 1
        
    curr_row += 1
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    ws[f'A{curr_row}'] = "DATOS LABORALES DE AFILIADO/A IESS"
    ws[f'A{curr_row}'].font = font_bold
    ws[f'A{curr_row}'].fill = section_fill
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    for col in ['A', 'B', 'C', 'D']:
        ws[f'{col}{curr_row}'].border = thin_border
    curr_row += 1
    
    empresa_rows = [
        ("Centro laboral:", data.get("empresa_nombre", "")),
        ("Dirección:", data.get("empresa_direccion", "")),
        ("Puesto de trabajo:", data.get("puesto_trabajo", "")),
        ("Descripción del puesto:", data.get("descripcion_puesto", ""))
    ]
    for label, val in empresa_rows:
        ws[f'A{curr_row}'] = label
        ws[f'A{curr_row}'].font = font_bold
        ws[f'A{curr_row}'].border = thin_border
        ws[f'A{curr_row}'].fill = header_fill
        
        ws.merge_cells(f'B{curr_row}:D{curr_row}')
        ws[f'B{curr_row}'] = val
        ws[f'B{curr_row}'].font = font_regular
        for col in ['B', 'C', 'D']:
            ws[f'{col}{curr_row}'].border = thin_border
        curr_row += 1
        
    curr_row += 1
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    ws[f'A{curr_row}'] = "DETALLES DEL DIAGNÓSTICO Y REPOSO MÉDICO"
    ws[f'A{curr_row}'].font = font_bold
    ws[f'A{curr_row}'].fill = section_fill
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    for col in ['A', 'B', 'C', 'D']:
        ws[f'{col}{curr_row}'].border = thin_border
    curr_row += 1
    
    diag_rows = [
        ("Tipo de contingencia:", data.get("tipo_contingencia", "")),
        ("Síntomas:", data.get("sintomas", "")),
        ("Diagnóstico:", data.get("diagnostico", "")),
        ("Tratamiento:", data.get("tratamiento", "")),
        ("Reposo:", data.get("reposo_descripcion", "")),
        ("Desde:", data.get("fecha_desde", "")),
        ("Hasta:", data.get("fecha_hasta", ""))
    ]
    for label, val in diag_rows:
        ws[f'A{curr_row}'] = label
        ws[f'A{curr_row}'].font = font_bold
        ws[f'A{curr_row}'].border = thin_border
        ws[f'A{curr_row}'].fill = header_fill
        
        ws.merge_cells(f'B{curr_row}:D{curr_row}')
        ws[f'B{curr_row}'] = val
        ws[f'B{curr_row}'].font = font_regular
        for col in ['B', 'C', 'D']:
            ws[f'{col}{curr_row}'].border = thin_border
        curr_row += 1
        
    curr_row += 1
    ws.merge_cells(f'A{curr_row}:D{curr_row+1}')
    ws[f'A{curr_row}'] = "El presente certificado dental puede ser utilizado para los fines que fue requerido. Y es lo que esta Clínica Dental puede Certificar en honor a la verdad."
    ws[f'A{curr_row}'].font = font_small
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for r in range(curr_row, curr_row+2):
        for col in ['A', 'B', 'C', 'D']:
            ws[f'{col}{r}'].border = thin_border
    curr_row += 3
    
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    ws[f'A{curr_row}'] = f"ATENTAMENTE: {data.get('doctor_nombre', '')} C.I {data.get('doctor_cedula', '')}"
    ws[f'A{curr_row}'].font = font_bold
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    curr_row += 1
    
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    ws[f'A{curr_row}'] = f"{data.get('doctor_email', '')} Telef: {data.get('doctor_telefono', '')}"
    ws[f'A{curr_row}'].font = font_regular
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    curr_row += 1
    
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    ws[f'A{curr_row}'] = f"{data.get('doctor_especialidad', 'ODONTÓLOGA ESPECIALISTA EN REHABILITACIÓN ORAL')}"
    ws[f'A{curr_row}'].font = font_bold
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    curr_row += 2
    
    ws.merge_cells(f'A{curr_row}:D{curr_row}')
    s_dir = data.get("sucursal_emision_direccion") or "José de Soto OE4-35 Y Ave. La Prensa, San José Del Condado, Quito, Provincia Pichincha"
    s_tel = data.get("sucursal_emision_telefono") or "0998899655"
    ws[f'A{curr_row}'] = f"{s_dir} | TELEF. {s_tel}"
    ws[f'A{curr_row}'].font = font_small
    ws[f'A{curr_row}'].alignment = Alignment(horizontal="center")
    
    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


class CertificadoCreate(BaseModel):
    fecha_emision: str = ""
    paciente_id: Optional[int] = None
    paciente_nombre: str
    paciente_cedula: Optional[str] = ""
    paciente_edad: Optional[str] = ""
    paciente_historia_clinica: Optional[str] = ""
    paciente_domicilio: Optional[str] = ""
    paciente_provincia: Optional[str] = "Pichincha"
    paciente_canton: Optional[str] = "Quito"
    paciente_telefono: Optional[str] = ""
    empresa_nombre: Optional[str] = ""
    empresa_direccion: Optional[str] = ""
    puesto_trabajo: Optional[str] = ""
    descripcion_puesto: Optional[str] = ""
    tipo_contingencia: Optional[str] = "Enfermedad General"
    sintomas: Optional[str] = ""
    diagnostico: Optional[str] = ""
    tratamiento: Optional[str] = ""
    reposo_descripcion: Optional[str] = ""
    dias_reposo: Optional[int] = 1
    fecha_desde: Optional[str] = ""
    fecha_hasta: Optional[str] = ""
    doctor_id: Optional[int] = None
    doctor_nombre: Optional[str] = ""
    doctor_cedula: Optional[str] = ""
    doctor_email: Optional[str] = ""
    doctor_telefono: Optional[str] = ""
    doctor_especialidad: Optional[str] = ""
    sucursal_emision_nombre: Optional[str] = ""
    sucursal_emision_direccion: Optional[str] = ""
    sucursal_emision_telefono: Optional[str] = ""

@app.get("/recepcion/certificados", response_class=HTMLResponse)
def view_certificados_page():
    return FileResponse("static/certificados.html")

@app.get("/api/certificados")
def list_certificados(
    sucursal_id: Optional[str] = None,
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    
    query = select(CertificadoMedico)
    if sucursal_id is not None and sucursal_id.strip() != "":
        s_val = sucursal_id.strip().lower()
        if s_val not in ("all", "0"):
            try:
                target_s_id = int(s_val)
                query = query.outerjoin(Paciente, CertificadoMedico.paciente_id == Paciente.id).where(
                    or_(CertificadoMedico.sucursal_id == target_s_id, Paciente.sucursal_id == target_s_id)
                )
            except ValueError:
                pass

    query = query.order_by(CertificadoMedico.id.desc())
    certs = session.exec(query).all()

    results = []
    for c in certs:
        c_dict = c.dict()
        p_suc_nombre = ""
        
        # 1. Try finding patient sucursal by paciente_id
        if c.paciente_id:
            p = session.get(Paciente, c.paciente_id)
            if p and p.sucursal:
                p_suc_nombre = p.sucursal.nombre

        # 2. If missing, try by historia_clinica match
        if not p_suc_nombre and c.paciente_historia_clinica:
            p = session.exec(select(Paciente).where(Paciente.historia_clinica == c.paciente_historia_clinica)).first()
            if p and p.sucursal:
                p_suc_nombre = p.sucursal.nombre

        # 3. Fallback by HC prefix if still unknown
        if not p_suc_nombre and c.paciente_historia_clinica:
            hc_upper = c.paciente_historia_clinica.upper()
            if "HC-EL" in hc_upper or "HC-CON" in hc_upper:
                p_suc_nombre = "SAN JOSE DEL CONDADO"
            elif "HC-LA" in hc_upper or "HC-MAG" in hc_upper:
                p_suc_nombre = "LA MAGDALENA HEALTHY DENTAL"

        c_dict["paciente_sucursal_nombre"] = p_suc_nombre or c.sucursal_emision_nombre or "General"
        results.append(c_dict)

    return results

@app.post("/api/certificados")
def create_certificado(cert: CertificadoCreate, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    if not user.sucursal_id:
        raise HTTPException(status_code=400, detail="Usuario no tiene sucursal asignada")
    
    nuevo_cert = CertificadoMedico(
        fecha_emision=cert.fecha_emision,
        paciente_id=cert.paciente_id,
        paciente_nombre=cert.paciente_nombre,
        paciente_cedula=cert.paciente_cedula,
        paciente_edad=cert.paciente_edad,
        paciente_historia_clinica=cert.paciente_historia_clinica,
        paciente_domicilio=cert.paciente_domicilio,
        paciente_provincia=cert.paciente_provincia,
        paciente_canton=cert.paciente_canton,
        paciente_telefono=cert.paciente_telefono,
        empresa_nombre=cert.empresa_nombre,
        empresa_direccion=cert.empresa_direccion,
        puesto_trabajo=cert.puesto_trabajo,
        descripcion_puesto=cert.descripcion_puesto,
        tipo_contingencia=cert.tipo_contingencia,
        sintomas=cert.sintomas,
        diagnostico=cert.diagnostico,
        tratamiento=cert.tratamiento,
        reposo_descripcion=cert.reposo_descripcion,
        dias_reposo=cert.dias_reposo,
        fecha_desde=cert.fecha_desde,
        fecha_hasta=cert.fecha_hasta,
        doctor_id=cert.doctor_id,
        doctor_nombre=cert.doctor_nombre,
        doctor_cedula=cert.doctor_cedula,
        doctor_email=cert.doctor_email,
        doctor_telefono=cert.doctor_telefono,
        doctor_especialidad=cert.doctor_especialidad,
        sucursal_emision_nombre=cert.sucursal_emision_nombre,
        sucursal_emision_direccion=cert.sucursal_emision_direccion,
        sucursal_emision_telefono=cert.sucursal_emision_telefono,
        sucursal_id=user.sucursal_id,
        usuario_id=user.id
    )
    session.add(nuevo_cert)
    session.commit()
    session.refresh(nuevo_cert)
    return nuevo_cert

@app.put("/api/certificados/{cert_id}")
def update_certificado(cert_id: int, cert: CertificadoCreate, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    
    db_cert = session.get(CertificadoMedico, cert_id)
    if not db_cert:
        raise HTTPException(status_code=404, detail="Certificado no encontrado")
        
    if user.role != "admin" and db_cert.sucursal_id != user.sucursal_id:
        raise HTTPException(status_code=403, detail="No puedes editar certificados de otra sucursal")

    db_cert.fecha_emision = cert.fecha_emision
    db_cert.paciente_id = cert.paciente_id
    db_cert.paciente_nombre = cert.paciente_nombre
    db_cert.paciente_cedula = cert.paciente_cedula
    db_cert.paciente_edad = cert.paciente_edad
    db_cert.paciente_historia_clinica = cert.paciente_historia_clinica
    db_cert.paciente_domicilio = cert.paciente_domicilio
    db_cert.paciente_provincia = cert.paciente_provincia
    db_cert.paciente_canton = cert.paciente_canton
    db_cert.paciente_telefono = cert.paciente_telefono
    db_cert.empresa_nombre = cert.empresa_nombre
    db_cert.empresa_direccion = cert.empresa_direccion
    db_cert.puesto_trabajo = cert.puesto_trabajo
    db_cert.descripcion_puesto = cert.descripcion_puesto
    db_cert.tipo_contingencia = cert.tipo_contingencia
    db_cert.sintomas = cert.sintomas
    db_cert.diagnostico = cert.diagnostico
    db_cert.tratamiento = cert.tratamiento
    db_cert.reposo_descripcion = cert.reposo_descripcion
    db_cert.dias_reposo = cert.dias_reposo
    db_cert.fecha_desde = cert.fecha_desde
    db_cert.fecha_hasta = cert.fecha_hasta
    db_cert.doctor_id = cert.doctor_id
    db_cert.doctor_nombre = cert.doctor_nombre
    db_cert.doctor_cedula = cert.doctor_cedula
    db_cert.doctor_email = cert.doctor_email
    db_cert.doctor_telefono = cert.doctor_telefono
    db_cert.doctor_especialidad = cert.doctor_especialidad
    db_cert.sucursal_emision_nombre = cert.sucursal_emision_nombre
    db_cert.sucursal_emision_direccion = cert.sucursal_emision_direccion
    db_cert.sucursal_emision_telefono = cert.sucursal_emision_telefono
    
    session.commit()
    session.refresh(db_cert)
    return db_cert

@app.get("/api/certificados/{cert_id}")
def get_certificado(cert_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    cert = session.get(CertificadoMedico, cert_id)
    if not cert:
        raise HTTPException(status_code=404, detail="Certificado no encontrado")
    return cert

@app.delete("/api/certificados/{cert_id}")
def delete_certificado(cert_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    cert = session.get(CertificadoMedico, cert_id)
    if not cert:
        raise HTTPException(status_code=404, detail="Certificado no encontrado")
    session.delete(cert)
    session.commit()
    return {"message": "Certificado eliminado exitosamente"}

@app.post("/api/certificados/generar-excel-directo")
def generar_excel_directo(cert: CertificadoCreate, user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    data = cert.dict()
    stream = build_certificado_excel_workbook(data)
    clean_p_name = (cert.paciente_nombre or 'Paciente').strip().replace(' ', '_')
    filename = f"IESS_{clean_p_name}.xlsx"
    return Response(
        content=stream.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@app.get("/api/certificados/{cert_id}/exportar-excel")
def exportar_excel_certificado(cert_id: int, session: Session = Depends(get_session), user: User = Depends(get_current_user)):
    if user.role not in ("admin", "recepcion"):
        raise HTTPException(status_code=403, detail="Acceso denegado")
    cert = session.get(CertificadoMedico, cert_id)
    if not cert:
        raise HTTPException(status_code=404, detail="Certificado no encontrado")
    
    data = {
        "fecha_emision": cert.fecha_emision,
        "paciente_nombre": cert.paciente_nombre,
        "paciente_cedula": cert.paciente_cedula,
        "paciente_edad": cert.paciente_edad,
        "paciente_historia_clinica": cert.paciente_historia_clinica,
        "paciente_domicilio": cert.paciente_domicilio,
        "paciente_provincia": cert.paciente_provincia,
        "paciente_canton": cert.paciente_canton,
        "paciente_telefono": cert.paciente_telefono,
        "empresa_nombre": cert.empresa_nombre,
        "empresa_direccion": cert.empresa_direccion,
        "puesto_trabajo": cert.puesto_trabajo,
        "descripcion_puesto": cert.descripcion_puesto,
        "tipo_contingencia": cert.tipo_contingencia,
        "sintomas": cert.sintomas,
        "diagnostico": cert.diagnostico,
        "tratamiento": cert.tratamiento,
        "reposo_descripcion": cert.reposo_descripcion,
        "fecha_desde": cert.fecha_desde,
        "fecha_hasta": cert.fecha_hasta,
        "doctor_nombre": cert.doctor_nombre,
        "doctor_cedula": cert.doctor_cedula,
        "doctor_email": cert.doctor_email,
        "doctor_telefono": cert.doctor_telefono,
        "doctor_especialidad": cert.doctor_especialidad,
        "sucursal_emision_nombre": cert.sucursal_emision_nombre,
        "sucursal_emision_direccion": cert.sucursal_emision_direccion,
        "sucursal_emision_telefono": cert.sucursal_emision_telefono,
    }
    stream = build_certificado_excel_workbook(data)
    clean_p_name = (cert.paciente_nombre or 'Paciente').strip().replace(' ', '_')
    filename = f"IESS_{clean_p_name}.xlsx"
    return Response(
        content=stream.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.get("/api/dashboard/economico")
def get_dashboard_economico(
    mes: Optional[int] = Query(default=None),
    anio: Optional[int] = Query(default=None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado")
        
    hoy = datetime.now()
    target_mes = mes or hoy.month
    target_anio = anio or hoy.year
    
    sucursales = session.exec(select(Sucursal)).all()
    
    resultados = []
    total_ingresos_red = 0
    total_egresos_red = 0
    
    for suc in sucursales:
        # Sum Pagos (Ingresos)
        pagos = session.exec(
            select(func.sum(Pago.monto))
            .join(Atencion, Pago.atencion_id == Atencion.id)
            .where(Atencion.sucursal_id == suc.id)
            .where(extract('month', Pago.fecha) == target_mes)
            .where(extract('year', Pago.fecha) == target_anio)
        ).first() or 0
        
        # Eliminado: Sum Abonos (Ya no se consideran como ingresos directos hasta que se consumen en un Pago)
        
        # Otros Ingresos (Registrados en tabla Gasto con tipo = 'INGRESO')
        otros_ingresos = session.exec(
            select(func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == suc.id)
            .where(Gasto.tipo == 'INGRESO')
            .where(extract('month', Gasto.fecha) == target_mes)
            .where(extract('year', Gasto.fecha) == target_anio)
        ).first() or 0
        
        # Sum Gastos Operativos (Egresos), excluyendo ingresos y RETIRO SOCIOS
        gastos = session.exec(
            select(func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == suc.id)
            .where((Gasto.tipo == 'EGRESO') | (Gasto.tipo == None))
            .where(Gasto.categoria != 'RETIRO SOCIOS')
            .where(extract('month', Gasto.fecha) == target_mes)
            .where(extract('year', Gasto.fecha) == target_anio)
        ).first() or 0
        
        total_ingresos = float(pagos) + float(otros_ingresos)
        total_egresos = float(gastos)
        utilidad = total_ingresos - total_egresos
        
        resultados.append({
            "sucursal_id": suc.id,
            "sucursal_nombre": suc.nombre,
            "ingresos": total_ingresos,
            "egresos": total_egresos,
            "utilidad": utilidad
        })
        
        total_ingresos_red += total_ingresos
        total_egresos_red += total_egresos
        
    return {
        "mes": target_mes,
        "anio": target_anio,
        "detalles": resultados,
        "consolidado": {
            "ingresos": total_ingresos_red,
            "egresos": total_egresos_red,
            "utilidad": total_ingresos_red - total_egresos_red
        }
    }

@app.get("/api/dashboard/economico/mensual")
def get_dashboard_economico_mensual(
    anio: Optional[int] = Query(default=None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado")
        
    target_anio = anio or datetime.now().year
    sucursales = session.exec(select(Sucursal)).all()
    
    consolidado = {m: {"ingresos": 0.0, "egresos": 0.0, "utilidad": 0.0} for m in range(1, 13)}
    sucursales_data = {}
    
    for suc in sucursales:
        meses_data = {m: {"ingresos": 0.0, "egresos": 0.0, "utilidad": 0.0} for m in range(1, 13)}
        
        # Pagos
        pagos = session.exec(
            select(extract('month', Pago.fecha), func.sum(Pago.monto))
            .join(Atencion, Pago.atencion_id == Atencion.id)
            .where(Atencion.sucursal_id == suc.id)
            .where(extract('year', Pago.fecha) == target_anio)
            .group_by(extract('month', Pago.fecha))
        ).all()
        for p in pagos:
            meses_data[int(p[0])]["ingresos"] += float(p[1])
            
        # Otros Ingresos
        otros_ingresos = session.exec(
            select(extract('month', Gasto.fecha), func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == suc.id)
            .where(Gasto.tipo == 'INGRESO')
            .where(extract('year', Gasto.fecha) == target_anio)
            .group_by(extract('month', Gasto.fecha))
        ).all()
        for oi in otros_ingresos:
            meses_data[int(oi[0])]["ingresos"] += float(oi[1])
            
        # Gastos
        gastos = session.exec(
            select(extract('month', Gasto.fecha), func.sum(Gasto.monto))
            .where(Gasto.sucursal_id == suc.id)
            .where((Gasto.tipo == 'EGRESO') | (Gasto.tipo == None))
            .where(Gasto.categoria != 'RETIRO SOCIOS')
            .where(extract('year', Gasto.fecha) == target_anio)
            .group_by(extract('month', Gasto.fecha))
        ).all()
        for g in gastos:
            meses_data[int(g[0])]["egresos"] += float(g[1])
            
        sucursales_data[suc.id] = {
            "nombre": suc.nombre,
            "data": []
        }
        
        for m in range(1, 13):
            util = meses_data[m]["ingresos"] - meses_data[m]["egresos"]
            meses_data[m]["utilidad"] = util
            
            consolidado[m]["ingresos"] += meses_data[m]["ingresos"]
            consolidado[m]["egresos"] += meses_data[m]["egresos"]
            consolidado[m]["utilidad"] += util
            
            sucursales_data[suc.id]["data"].append({
                "mes": m,
                "ingresos": meses_data[m]["ingresos"],
                "egresos": meses_data[m]["egresos"],
                "utilidad": meses_data[m]["utilidad"]
            })
            
    consolidado_list = []
    for m in range(1, 13):
        consolidado_list.append({
            "mes": m,
            "ingresos": consolidado[m]["ingresos"],
            "egresos": consolidado[m]["egresos"],
            "utilidad": consolidado[m]["utilidad"]
        })
        
    return {
        "anio": target_anio,
        "consolidado": consolidado_list,
        "sucursales": list(sucursales_data.values())
    }


@app.get("/api/dashboard/eficiencia")
def get_dashboard_eficiencia(
    mes: Optional[int] = Query(default=None),
    anio: Optional[int] = Query(default=None),
    sucursal_id: Optional[str] = Query(default=None),
    session: Session = Depends(get_session),
    user: User = Depends(get_current_user)
):
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Acceso denegado")
        
    hoy = datetime.now()
    target_mes = mes or hoy.month
    target_anio = anio or hoy.year
    
    all_sucursales = session.exec(select(Sucursal)).all()
    
    if sucursal_id and str(sucursal_id).strip().lower() not in ("all", "0", ""):
        selected_suc_id = int(sucursal_id)
        target_sucs = [s for s in all_sucursales if s.id == selected_suc_id]
    else:
        selected_suc_id = None
        target_sucs = all_sucursales

    suc_ids = tuple([s.id for s in target_sucs]) or (0,)

    # 1. Pagos recibidos
    q_pagos = text("""
        SELECT COALESCE(SUM(p.monto), 0)
        FROM pago p
        JOIN atencion a ON p.atencion_id = a.id
        WHERE a.sucursal_id IN :suc_ids
          AND EXTRACT(month FROM p.fecha) = :mes
          AND EXTRACT(year FROM p.fecha) = :anio
    """)
    pagos = session.execute(q_pagos, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).scalar() or 0

    # Otros Ingresos
    q_otros_ing = text("""
        SELECT COALESCE(SUM(g.monto), 0)
        FROM gasto g
        WHERE g.sucursal_id IN :suc_ids
          AND g.tipo = 'INGRESO'
          AND EXTRACT(month FROM g.fecha) = :mes
          AND EXTRACT(year FROM g.fecha) = :anio
    """)
    otros_ing = session.execute(q_otros_ing, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).scalar() or 0

    total_ingresos = float(pagos) + float(otros_ing)

    # 2. Gastos operativos (excluye retiro de socios)
    q_gastos = text("""
        SELECT COALESCE(SUM(g.monto), 0)
        FROM gasto g
        WHERE g.sucursal_id IN :suc_ids
          AND (g.tipo = 'EGRESO' OR g.tipo IS NULL)
          AND (g.categoria != 'RETIRO SOCIOS' OR g.categoria IS NULL)
          AND EXTRACT(month FROM g.fecha) = :mes
          AND EXTRACT(year FROM g.fecha) = :anio
    """)
    egresos_operativos = float(session.execute(q_gastos, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).scalar() or 0)

    # 3. Producción valorada, pacientes y citas
    q_prod = text("""
        SELECT 
            COALESCE(SUM(ad.precio_unitario * COALESCE(ad.cantidad, 1)), 0) as produccion_valorada,
            COUNT(DISTINCT a.paciente_id) as pacientes_unicos,
            COUNT(DISTINCT a.id) as total_citas,
            COALESCE(SUM(COALESCE(ad.cantidad, 1)), 0) as total_tratamientos
        FROM atencion a
        JOIN atenciondetalle ad ON a.id = ad.atencion_id
        WHERE a.sucursal_id IN :suc_ids
          AND EXTRACT(month FROM a.fecha) = :mes
          AND EXTRACT(year FROM a.fecha) = :anio
    """)
    prod_row = session.execute(q_prod, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).first()
    produccion_valorada = float(prod_row.produccion_valorada) if prod_row else 0.0
    pacientes_unicos = prod_row.pacientes_unicos if prod_row else 0
    total_citas = prod_row.total_citas if prod_row else 0
    total_tratamientos = int(prod_row.total_tratamientos) if prod_row else 0

    utilidad_operativa = total_ingresos - egresos_operativos
    costo_por_dolar = round(egresos_operativos / total_ingresos, 2) if total_ingresos > 0 else 0.0
    margen_operativo_pct = round((utilidad_operativa / total_ingresos) * 100, 1) if total_ingresos > 0 else 0.0
    ticket_promedio = round(total_ingresos / pacientes_unicos, 2) if pacientes_unicos > 0 else 0.0
    produccion_promedio = round(produccion_valorada / pacientes_unicos, 2) if pacientes_unicos > 0 else 0.0
    costo_por_paciente = round(egresos_operativos / pacientes_unicos, 2) if pacientes_unicos > 0 else 0.0
    tratamientos_por_cita = round(total_tratamientos / total_citas, 2) if total_citas > 0 else 0.0
    eficacia_cobranza_pct = round((total_ingresos / produccion_valorada) * 100, 1) if produccion_valorada > 0 else 100.0

    # 4. Desglose por Doctor
    q_doctores = text("""
        SELECT 
            COALESCE(d.id, 0) as doctor_id,
            COALESCE(d.nombres || ' ' || d.apellidos, 'Sin Asignar') as doctor_nombre,
            COUNT(DISTINCT a.paciente_id) as pacientes_unicos,
            COUNT(DISTINCT a.id) as total_citas,
            COALESCE(SUM(COALESCE(ad.cantidad, 1)), 0) as total_tratamientos,
            COALESCE(SUM(ad.precio_unitario * COALESCE(ad.cantidad, 1)), 0) as produccion_total
        FROM atencion a
        JOIN atenciondetalle ad ON a.id = ad.atencion_id
        LEFT JOIN doctor d ON ad.doctor_id = d.id
        WHERE a.sucursal_id IN :suc_ids
          AND EXTRACT(month FROM a.fecha) = :mes
          AND EXTRACT(year FROM a.fecha) = :anio
        GROUP BY d.id, d.nombres, d.apellidos
        ORDER BY produccion_total DESC
    """)
    doc_rows = session.execute(q_doctores, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).fetchall()
    doctores_data = []
    for r in doc_rows:
        p_tot = float(r.produccion_total)
        p_unic = r.pacientes_unicos or 0
        prom_p = round(p_tot / p_unic, 2) if p_unic > 0 else 0.0
        aport_pct = round((p_tot / produccion_valorada) * 100, 1) if produccion_valorada > 0 else 0.0
        doctores_data.append({
            "doctor_id": r.doctor_id,
            "doctor_nombre": r.doctor_nombre,
            "pacientes_unicos": p_unic,
            "total_citas": r.total_citas or 0,
            "total_tratamientos": int(r.total_tratamientos or 0),
            "produccion_total": p_tot,
            "promedio_por_paciente": prom_p,
            "porcentaje_aportacion": aport_pct
        })

    # 5. Top Tratamientos
    q_top = text("""
        SELECT 
            t.id, t.nombre, t.codigo,
            COALESCE(SUM(COALESCE(ad.cantidad, 1)), 0) as cantidad,
            COALESCE(SUM(ad.precio_unitario * COALESCE(ad.cantidad, 1)), 0) as valor_total
        FROM atencion a
        JOIN atenciondetalle ad ON a.id = ad.atencion_id
        JOIN tratamiento t ON ad.tratamiento_id = t.id
        WHERE a.sucursal_id IN :suc_ids
          AND EXTRACT(month FROM a.fecha) = :mes
          AND EXTRACT(year FROM a.fecha) = :anio
        GROUP BY t.id, t.nombre, t.codigo
        ORDER BY cantidad DESC
        LIMIT 10
    """)
    top_rows = session.execute(q_top, {"suc_ids": suc_ids, "mes": target_mes, "anio": target_anio}).fetchall()
    top_tratamientos = [{
        "id": r.id,
        "nombre": r.nombre,
        "codigo": r.codigo,
        "cantidad": int(r.cantidad),
        "valor_total": float(r.valor_total)
    } for r in top_rows]

    # 6. Comparativo por sucursal si es consolidado
    sucursales_comp = []
    if not selected_suc_id:
        for s in all_sucursales:
            s_id = s.id
            p_s = session.execute(text("""
                SELECT COALESCE(SUM(p.monto), 0)
                FROM pago p JOIN atencion a ON p.atencion_id = a.id
                WHERE a.sucursal_id = :sid AND EXTRACT(month FROM p.fecha) = :mes AND EXTRACT(year FROM p.fecha) = :anio
            """), {"sid": s_id, "mes": target_mes, "anio": target_anio}).scalar() or 0
            oi_s = session.execute(text("""
                SELECT COALESCE(SUM(g.monto), 0)
                FROM gasto g
                WHERE g.sucursal_id = :sid AND g.tipo = 'INGRESO' AND EXTRACT(month FROM g.fecha) = :mes AND EXTRACT(year FROM g.fecha) = :anio
            """), {"sid": s_id, "mes": target_mes, "anio": target_anio}).scalar() or 0
            ing_s = float(p_s) + float(oi_s)

            egr_s = float(session.execute(text("""
                SELECT COALESCE(SUM(g.monto), 0)
                FROM gasto g
                WHERE g.sucursal_id = :sid AND (g.tipo = 'EGRESO' OR g.tipo IS NULL) AND (g.categoria != 'RETIRO SOCIOS' OR g.categoria IS NULL) AND EXTRACT(month FROM g.fecha) = :mes AND EXTRACT(year FROM g.fecha) = :anio
            """), {"sid": s_id, "mes": target_mes, "anio": target_anio}).scalar() or 0)

            prow = session.execute(text("""
                SELECT 
                    COALESCE(SUM(ad.precio_unitario * COALESCE(ad.cantidad, 1)), 0) as prod,
                    COUNT(DISTINCT a.paciente_id) as pacs,
                    COUNT(DISTINCT a.id) as citas,
                    COALESCE(SUM(COALESCE(ad.cantidad, 1)), 0) as trats
                FROM atencion a JOIN atenciondetalle ad ON a.id = ad.atencion_id
                WHERE a.sucursal_id = :sid AND EXTRACT(month FROM a.fecha) = :mes AND EXTRACT(year FROM a.fecha) = :anio
            """), {"sid": s_id, "mes": target_mes, "anio": target_anio}).first()
            prod_s = float(prow.prod) if prow else 0.0
            pacs_s = prow.pacs if prow else 0
            citas_s = prow.citas if prow else 0
            trats_s = int(prow.trats) if prow else 0

            c_dolar_s = round(egr_s / ing_s, 2) if ing_s > 0 else 0.0
            c_pac_s = round(egr_s / pacs_s, 2) if pacs_s > 0 else 0.0
            ticket_s = round(ing_s / pacs_s, 2) if pacs_s > 0 else 0.0
            margen_s = round(((ing_s - egr_s) / ing_s) * 100, 1) if ing_s > 0 else 0.0

            sucursales_comp.append({
                "sucursal_id": s_id,
                "sucursal_nombre": s.nombre,
                "ingresos": ing_s,
                "egresos": egr_s,
                "utilidad": ing_s - egr_s,
                "produccion": prod_s,
                "pacientes_unicos": pacs_s,
                "citas_totales": citas_s,
                "tratamientos_totales": trats_s,
                "costo_por_dolar": c_dolar_s,
                "costo_por_paciente": c_pac_s,
                "ticket_promedio": ticket_s,
                "margen_operativo_pct": margen_s
            })

    return {
        "mes": target_mes,
        "anio": target_anio,
        "sucursal_id": selected_suc_id,
        "sucursales_lista": [{"id": s.id, "nombre": s.nombre} for s in all_sucursales],
        "kpis": {
            "ingresos_cobrados": total_ingresos,
            "egresos_operativos": egresos_operativos,
            "utilidad_operativa": utilidad_operativa,
            "produccion_valorada": produccion_valorada,
            "pacientes_unicos": pacientes_unicos,
            "total_citas": total_citas,
            "total_tratamientos": total_tratamientos,
            "costo_por_dolar": costo_por_dolar,
            "margen_operativo_pct": margen_operativo_pct,
            "ticket_promedio": ticket_promedio,
            "produccion_promedio": produccion_promedio,
            "costo_por_paciente": costo_por_paciente,
            "tratamientos_por_cita": tratamientos_por_cita,
            "eficacia_cobranza_pct": eficacia_cobranza_pct
        },
        "doctores": doctores_data,
        "top_tratamientos": top_tratamientos,
        "sucursales_comparativo": sucursales_comp
    }


# --- END API ROUTES ---

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)

