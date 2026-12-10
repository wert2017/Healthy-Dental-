from typing import Optional, List
from datetime import datetime, date
from decimal import Decimal
from sqlmodel import Field, Relationship, SQLModel

# --- Enums (Simulated with CONSTANTS or just Strings for simplicity) ---

class DoctorSucursal(SQLModel, table=True):
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id", primary_key=True)
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id", primary_key=True)


class Sucursal(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre: str = Field(unique=True)
    direccion: Optional[str] = None
    telefono: Optional[str] = Field(default=None)
    fondo_caja: Decimal = Field(default=Decimal("0"), max_digits=10, decimal_places=2)
    fondo_banco: Decimal = Field(default=Decimal("0"), max_digits=10, decimal_places=2)

    doctores: List["Doctor"] = Relationship(back_populates="sucursales", link_model=DoctorSucursal)

    def __str__(self):
        return self.nombre


class Doctor(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombres: str
    apellidos: str
    cedula: str = Field(unique=True)
    telefono: Optional[str] = None
    email: Optional[str] = None
    activo: bool = True
    google_calendar_id: Optional[str] = Field(default=None)
    max_citas_simultaneas: int = Field(default=2, description="Citas simultáneas permitidas")
    
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    sucursal: Optional[Sucursal] = Relationship()

    sucursales: List[Sucursal] = Relationship(back_populates="doctores", link_model=DoctorSucursal)

    atenciones: List["Atencion"] = Relationship(back_populates="doctor")
    citas: List["Cita"] = Relationship(back_populates="doctor")

    def __str__(self):
        return f"Dr. {self.nombres} {self.apellidos}"


class Paciente(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    tipo_identificacion: Optional[str] = Field(default="S/N")
    numero_identificacion: Optional[str] = Field(default=None, unique=True)
    nombres: str
    apellidos: Optional[str] = Field(default="")
    razon_social: Optional[str] = None
    historia_clinica: str = Field(unique=True)
    telefono: Optional[str] = Field(default="")
    email: Optional[str] = None
    sexo: Optional[str] = None
    edad: Optional[int] = None
    ciudad: Optional[str] = None
    activo: bool = True
    fecha_creacion: datetime = Field(default_factory=datetime.now)
    
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    sucursal: Optional["Sucursal"] = Relationship()

    # Doctor de cabecera / asignado
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id")
    doctor: Optional["Doctor"] = Relationship()
    
    # Billetera Virtual
    saldo_favor: Decimal = Field(default=0, max_digits=10, decimal_places=2)

    # Seguimiento de Ortodoncia
    ortodoncia_activa: bool = Field(default=False)
    ortodoncia_observacion: Optional[str] = Field(default=None)

    atenciones: List["Atencion"] = Relationship(back_populates="paciente", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    tratamientos_en_curso: List["TratamientoEnCurso"] = Relationship(back_populates="paciente", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    historial_abonos: List["HistorialAbono"] = Relationship(back_populates="paciente", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    citas: List["Cita"] = Relationship(back_populates="paciente", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    fotos: List["FotoPaciente"] = Relationship(back_populates="paciente", sa_relationship_kwargs={"cascade": "all, delete-orphan"})


    @property
    def nombre_mostrar(self):
        if self.tipo_identificacion == 'RUC' and self.razon_social:
            return self.razon_social
        return f"{self.nombres or ''} {self.apellidos or ''}".strip()

    def __str__(self):
        return self.nombre_mostrar


class FotoPaciente(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    paciente_id: int = Field(foreign_key="paciente.id")
    imagen_url: str
    categoria: str = Field(default="EXTRAORAL_FRONTAL")
    etapa: str = Field(default="INICIAL")
    fecha_toma: str = Field(default="")
    notas: Optional[str] = None
    fecha_registro: datetime = Field(default_factory=datetime.now)

    paciente: Optional[Paciente] = Relationship(back_populates="fotos")

    def __str__(self):
        return f"Foto #{self.id} (Paciente {self.paciente_id})"



class Tratamiento(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    codigo: str
    nombre: str
    precio_base: Decimal = Field(default=0, max_digits=10, decimal_places=2)
    activo: bool = True

    # Link to Recetas (Inventory)
    insumos_requeridos: List["Receta"] = Relationship(back_populates="tratamiento")

    def __str__(self):
        return self.nombre

class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)
    hashed_password: str
    role: str = Field(default="admin")
    # Usuario deshabilitado: no puede iniciar sesión ni usar el sistema; conserva su historial
    activo: bool = Field(default=True)

    # Links for Roles
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id")
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    
    doctor: Optional["Doctor"] = Relationship()
    sucursal: Optional["Sucursal"] = Relationship()

class TratamientoEnCurso(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    paciente_id: int = Field(foreign_key="paciente.id")
    tratamiento_id: int = Field(foreign_key="tratamiento.id")
    fecha_inicio: datetime = Field(default_factory=datetime.now)
    fecha_fin: Optional[datetime] = None
    activo: bool = True
    
    paciente: Optional["Paciente"] = Relationship(back_populates="tratamientos_en_curso")
    tratamiento: Optional["Tratamiento"] = Relationship()

class Atencion(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    fecha: datetime = Field(default_factory=datetime.now)
    observaciones: Optional[str] = None
    estado: str = "EN_PROCESO"
    validado: bool = False
    
    paciente_id: int = Field(foreign_key="paciente.id")
    paciente: Optional[Paciente] = Relationship(back_populates="atenciones")
    
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id")
    doctor: Optional[Doctor] = Relationship(back_populates="atenciones")
    
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    sucursal: Optional[Sucursal] = Relationship()
    
    detalles: List["AtencionDetalle"] = Relationship(back_populates="atencion", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    pagos: List["Pago"] = Relationship(back_populates="atencion", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    auditoria_atenciones: List["AuditoriaAtencion"] = Relationship(back_populates="atencion", sa_relationship_kwargs={"cascade": "all, delete-orphan"})

    @property
    def total_pagado(self) -> Decimal:
        return sum([p.monto for p in self.pagos])
    
    @property
    def total_atencion_valor(self) -> Decimal:
        return sum([d.total_calculado for d in self.detalles])

    @property
    def saldo_pendiente(self) -> Decimal:
        return self.total_atencion_valor - self.total_pagado

    def __str__(self):
        return f"Atención #{self.id}"

class AtencionDetalle(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    atencion_id: int = Field(foreign_key="atencion.id")
    tratamiento_id: int = Field(foreign_key="tratamiento.id") # Optional link if needed
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id")
    

    cantidad: int = 1
    precio_unitario: Decimal = Field(max_digits=10, decimal_places=2)
    porcentaje_comision: Decimal = Field(default=0, max_digits=5, decimal_places=2)
    
    # Payroll / Commissions Tracking
    comision_pagada: bool = Field(default=False)
    comision_pagada_monto: float = Field(default=0.0)
    fecha_pago_comision: Optional[datetime] = None
    vendedor_id: Optional[int] = Field(default=None, foreign_key="user.id") # Usually for secretaries selling kits
    
    # Relationships
    atencion: Optional[Atencion] = Relationship(back_populates="detalles")
    tratamiento: Optional[Tratamiento] = Relationship()
    doctor: Optional[Doctor] = Relationship()
    vendedor: Optional[User] = Relationship()
    
    @property
    def total_calculado(self) -> Decimal:
        return self.precio_unitario * self.cantidad
    
    @property
    def comision_valor(self) -> Decimal:
        return self.total_calculado * (self.porcentaje_comision / 100)

    def __str__(self):
        return f"Detalle #{self.id} (Atención #{self.atencion_id})"

class Pago(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    atencion_id: int = Field(foreign_key="atencion.id")
    
    fecha: datetime = Field(default_factory=datetime.now)
    forma_pago: str # EFECTIVO, TRANSFERENCIA, TARJETA
    monto: Decimal = Field(max_digits=10, decimal_places=2)
    referencia: Optional[str] = None # Transaction ID for transfers

    atencion: Optional[Atencion] = Relationship(back_populates="pagos")

    def __str__(self):
        return f"{self.forma_pago} — ${self.monto}"

class AuditoriaAtencion(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    atencion_id: Optional[int] = Field(default=None, foreign_key="atencion.id")
    usuario_id: Optional[int] = Field(default=None, foreign_key="user.id")
    fecha: datetime = Field(default_factory=datetime.now)
    accion: str
    descripcion: str
    
    atencion: Optional["Atencion"] = Relationship(back_populates="auditoria_atenciones")
    usuario: Optional["User"] = Relationship()

class HistorialAbono(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    paciente_id: int = Field(foreign_key="paciente.id")
    usuario_id: Optional[int] = Field(default=None, foreign_key="user.id")
    atencion_id: Optional[int] = Field(default=None, foreign_key="atencion.id")
    fecha: datetime = Field(default_factory=datetime.now)
    monto: Decimal = Field(max_digits=10, decimal_places=2)
    metodo_pago: str # EFECTIVO, TRANSFERENCIA, TARJETA
    concepto: Optional[str] = Field(default="Abono General")

    paciente: Optional["Paciente"] = Relationship(back_populates="historial_abonos")
    usuario: Optional["User"] = Relationship()

# --- INVENTORY MODELS (Level 3) ---

class Bodega(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre: str = Field(index=True)
    tipo: str = Field(default="PRINCIPAL") # PRINCIPAL, DOCTOR
    sucursal_id: int = Field(foreign_key="sucursal.id")
    doctor_id: Optional[int] = Field(default=None, foreign_key="user.id")
    activo: bool = True
    
    sucursal: Optional["Sucursal"] = Relationship()
    doctor: Optional["User"] = Relationship()

class Proveedor(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    ruc: Optional[str] = None
    nombre: str = Field(index=True)
    contacto: Optional[str] = None
    telefono: Optional[str] = None
    email: Optional[str] = None
    direccion: Optional[str] = None
    activo: bool = True
    
    insumos: List["Insumo"] = Relationship(back_populates="proveedor")
    compras: List["Compra"] = Relationship(back_populates="proveedor")

class Compra(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    proveedor_id: int = Field(foreign_key="proveedor.id")
    bodega_id: int = Field(foreign_key="bodega.id")
    usuario_id: int = Field(foreign_key="user.id")
    fecha: datetime = Field(default_factory=datetime.now)
    tipo_documento: str = Field(default="Factura") # Factura, Nota de Venta, Recibo
    numero_documento: Optional[str] = None
    numero_autorizacion: Optional[str] = None
    gasto_id: Optional[int] = Field(default=None, foreign_key="gasto.id")
    
    subtotal_15: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    subtotal_0: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    subtotal_sin_impuestos: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    iva_porcentaje: Decimal = Field(default=Decimal("15.00"), max_digits=5, decimal_places=2)
    monto_iva: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    descuento: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    monto_total: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    observaciones: Optional[str] = None
    
    proveedor: Optional["Proveedor"] = Relationship(back_populates="compras")
    bodega: Optional["Bodega"] = Relationship()
    usuario: Optional["User"] = Relationship()
    detalles: List["DetalleCompra"] = Relationship(back_populates="compra", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    
class DetalleCompra(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    compra_id: int = Field(foreign_key="compra.id")
    insumo_id: int = Field(foreign_key="insumo.id")
    cantidad: int = Field(default=1)
    precio_unitario: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    descuento: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    subtotal: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    tiene_iva: bool = Field(default=True)
    iva_porcentaje: Decimal = Field(default=Decimal("15.00"), max_digits=5, decimal_places=2)
    monto_iva: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    total_linea: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    
    compra: Optional["Compra"] = Relationship(back_populates="detalles")
    insumo: Optional["Insumo"] = Relationship()

class InventarioBodega(SQLModel, table=True):
    """Tracks stock level of an Insumo at a specific Bodega"""
    id: Optional[int] = Field(default=None, primary_key=True)
    
    bodega_id: int = Field(foreign_key="bodega.id")
    insumo_id: int = Field(foreign_key="insumo.id")
    
    stock_actual: int = Field(default=0)
    stock_minimo: int = Field(default=5)
    
    bodega: Optional["Bodega"] = Relationship()
    insumo: Optional["Insumo"] = Relationship(back_populates="inventarios_bodega")

class InventarioDoctor(SQLModel, table=True):
    """Level 3: Personal stock assigned to a Doctor (The 'Maletin')"""
    id: Optional[int] = Field(default=None, primary_key=True)
    
    doctor_id: int = Field(foreign_key="doctor.id")
    insumo_id: int = Field(foreign_key="insumo.id")
    
    stock_actual: int = Field(default=0)
    
    doctor: Optional[Doctor] = Relationship()
    insumo: Optional["Insumo"] = Relationship(back_populates="inventarios_doctor")

class Insumo(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    codigo: Optional[str] = Field(default=None, index=True)
    nombre: str = Field(index=True)
    descripcion: Optional[str] = None
    categoria: Optional[str] = Field(default="Materiales Dentales")
    precio: Decimal = Field(default=Decimal("0.00"), max_digits=10, decimal_places=2)
    unidad_medida: str # e.g. "Unidad", "Caja", "Jeringa", "ml"
    tiene_iva: bool = Field(default=True)
    iva_porcentaje: Decimal = Field(default=Decimal("15.00"), max_digits=5, decimal_places=2)
    
    # Bodega Central Stock
    stock_actual: int = Field(default=0) 
    stock_minimo: int = Field(default=5)
    
    # Proveedor Link
    proveedor_id: Optional[int] = Field(default=None, foreign_key="proveedor.id")
    proveedor: Optional[Proveedor] = Relationship(back_populates="insumos")
    
    recetas: List["Receta"] = Relationship(back_populates="insumo")
    inventarios_bodega: List["InventarioBodega"] = Relationship(back_populates="insumo")
    inventarios_doctor: List["InventarioDoctor"] = Relationship(back_populates="insumo")

    def __str__(self):
        return f"[{self.codigo or 'S/C'}] {self.nombre}"

class Receta(SQLModel, table=True):
    """Links a Tratamiento to an Insumo (The Recipe)"""
    id: Optional[int] = Field(default=None, primary_key=True)
    
    tratamiento_id: int = Field(foreign_key="tratamiento.id")
    insumo_id: int = Field(foreign_key="insumo.id")
    
    cantidad_requerida: int = Field(default=1, description="Quantity consumed per treatment")
    
    tratamiento: Optional[Tratamiento] = Relationship(back_populates="insumos_requeridos")
    insumo: Optional[Insumo] = Relationship(back_populates="recetas")

class CategoriaGasto(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre: str = Field(index=True, unique=True)
    activo: bool = True

    def __str__(self):
        return self.nombre


class Socio(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    nombre: str
    porcentaje_base: Decimal = Field(max_digits=5, decimal_places=2, default=0.00)
    saldo_inicial_utilidades: Decimal = Field(max_digits=10, decimal_places=2, default=0.00)
    activo: bool = Field(default=True)
    
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    sucursal: Optional[Sucursal] = Relationship()

    def __str__(self):
        return self.nombre


class SocioParticipacion(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    socio_id: int = Field(foreign_key="socio.id")
    anio: int
    mes: int
    porcentaje: Decimal = Field(max_digits=5, decimal_places=2)

    socio: Optional[Socio] = Relationship()


class Gasto(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    fecha: datetime = Field(default_factory=datetime.now)
    descripcion: str
    monto: Decimal = Field(max_digits=10, decimal_places=2)
    metodo_pago: str # EFECTIVO, TRANSFERENCIA
    categoria: Optional[str] = "GENERAL"
    responsable: Optional[str] = None # Name of the person who made the expense
    tipo: Optional[str] = Field(default="EGRESO")
    
    sucursal_id: int = Field(foreign_key="sucursal.id")
    usuario_id: int = Field(foreign_key="user.id")
    socio_id: Optional[int] = Field(default=None, foreign_key="socio.id")
    
    sucursal: Optional[Sucursal] = Relationship()
    usuario: Optional[User] = Relationship()
    socio: Optional[Socio] = Relationship()


class Cita(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    fecha_hora_inicio: datetime = Field(index=True)
    fecha_hora_fin: datetime
    paciente_id: Optional[int] = Field(default=None, foreign_key="paciente.id")
    doctor_id: int = Field(foreign_key="doctor.id")
    sucursal_id: int = Field(foreign_key="sucursal.id")
    motivo: Optional[str] = None
    estado: str = Field(default="PENDIENTE") # PENDIENTE, CONFIRMADA, ATENDIDA, CANCELADA
    google_event_id: Optional[str] = Field(default=None)
    fecha_creacion: datetime = Field(default_factory=datetime.now)

    paciente: Optional[Paciente] = Relationship(back_populates="citas")
    doctor: Optional[Doctor] = Relationship(back_populates="citas")
    sucursal: Optional[Sucursal] = Relationship()


class GoogleCalendarConfig(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    sucursal_id: int = Field(foreign_key="sucursal.id")
    access_token: str
    refresh_token: str
    token_expiry: datetime

    sucursal: Optional[Sucursal] = Relationship()


class CertificadoMedico(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    fecha_emision: str = Field(default="")
    
    # Datos Paciente (Editables)
    paciente_id: Optional[int] = Field(default=None, foreign_key="paciente.id")
    paciente_nombre: str = Field(index=True)
    paciente_cedula: Optional[str] = Field(default="")
    paciente_edad: Optional[str] = Field(default="")
    paciente_historia_clinica: Optional[str] = Field(default="")
    paciente_domicilio: Optional[str] = Field(default="")
    paciente_provincia: Optional[str] = Field(default="Pichincha")
    paciente_canton: Optional[str] = Field(default="Quito")
    paciente_telefono: Optional[str] = Field(default="")
    
    # Datos Laborales
    empresa_nombre: Optional[str] = Field(default="")
    empresa_direccion: Optional[str] = Field(default="")
    puesto_trabajo: Optional[str] = Field(default="")
    descripcion_puesto: Optional[str] = Field(default="")
    
    # Datos Médicos / Contingencia / Reposo
    tipo_contingencia: Optional[str] = Field(default="Enfermedad General")
    sintomas: Optional[str] = Field(default="")
    diagnostico: Optional[str] = Field(default="")
    tratamiento: Optional[str] = Field(default="")
    reposo_descripcion: Optional[str] = Field(default="")
    dias_reposo: Optional[int] = Field(default=1)
    fecha_desde: Optional[str] = Field(default="")
    fecha_hasta: Optional[str] = Field(default="")
    
    # Doctor firmante
    doctor_id: Optional[int] = Field(default=None, foreign_key="doctor.id")
    doctor_nombre: Optional[str] = Field(default="")
    doctor_cedula: Optional[str] = Field(default="")
    doctor_email: Optional[str] = Field(default="")
    doctor_telefono: Optional[str] = Field(default="")
    doctor_especialidad: Optional[str] = Field(default="")

    # Datos de la Sucursal de Emisión (Pie de página editable)
    sucursal_emision_nombre: Optional[str] = Field(default="")
    sucursal_emision_direccion: Optional[str] = Field(default="")
    sucursal_emision_telefono: Optional[str] = Field(default="")
    
    # Relaciones del sistema
    sucursal_id: int = Field(foreign_key="sucursal.id")
    usuario_id: int = Field(foreign_key="user.id")
    fecha_creacion: datetime = Field(default_factory=datetime.now)
    
    paciente: Optional[Paciente] = Relationship()
    doctor: Optional[Doctor] = Relationship()
    sucursal: Optional[Sucursal] = Relationship()
    usuario: Optional[User] = Relationship()


class CierreMes(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id", index=True)
    anio: int = Field(index=True)
    mes: int = Field(index=True)  # 1 a 12
    estado: str = Field(default="CERRADO")  # "CERRADO" o "ABIERTO"
    fecha_cierre: Optional[datetime] = Field(default_factory=datetime.now)
    usuario_cierre_id: Optional[int] = Field(default=None, foreign_key="user.id")
    fecha_reapertura: Optional[datetime] = None
    usuario_reapertura_id: Optional[int] = Field(default=None, foreign_key="user.id")
    motivo_reapertura: Optional[str] = None
    notas: Optional[str] = None

    sucursal: Optional[Sucursal] = Relationship()
    usuario_cierre: Optional[User] = Relationship(sa_relationship_kwargs={"foreign_keys": "[CierreMes.usuario_cierre_id]"})
    usuario_reapertura: Optional[User] = Relationship(sa_relationship_kwargs={"foreign_keys": "[CierreMes.usuario_reapertura_id]"})

    def __str__(self):
        return f"{self.mes:02d}/{self.anio} - {self.estado}"


class ConfiguracionCierre(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id", index=True)
    fecha_corte_automatica: Optional[datetime] = None
    cierre_automatico_activo: bool = Field(default=False)
    dia_cierre_mensual: Optional[int] = None
    ultima_actualizacion: Optional[datetime] = Field(default_factory=datetime.now)
    usuario_id: Optional[int] = Field(default=None, foreign_key="user.id")

    sucursal: Optional[Sucursal] = Relationship()
    usuario: Optional[User] = Relationship()

    def __str__(self):
        return f"Config Cierre (Activo: {self.cierre_automatico_activo})"



# --- DEUNA: transferencias recibidas (notificaciones enviadas por MacroDroid) ---

class PagoDeuna(SQLModel, table=True):
    __tablename__ = "pagos_deuna"

    id: Optional[int] = Field(default=None, primary_key=True)
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id", index=True)
    recibido_en: datetime = Field(default_factory=datetime.now, index=True)  # hora del servidor
    pagador_nombre: Optional[str] = Field(default=None, max_length=255)
    monto: Optional[Decimal] = Field(default=None, max_digits=10, decimal_places=2)
    cuenta_ultimos4: Optional[str] = Field(default=None, max_length=4)
    fecha_pago: Optional[date] = Field(default=None, index=True)
    titulo_raw: Optional[str] = None
    texto_raw: Optional[str] = None
    body_raw: Optional[str] = None
    hash_dedupe: str = Field(max_length=64, index=True)
    estado: str = Field(default="nuevo", max_length=20, index=True)  # nuevo | sin_parsear | conciliado | duplicado
    origen: Optional[str] = Field(default="DEUNA", max_length=10, index=True)  # DEUNA | PAYPHONE

    # Conciliación con el pago del paciente (uno de los dos)
    pago_id: Optional[int] = Field(default=None, foreign_key="pago.id")
    historial_abono_id: Optional[int] = Field(default=None, foreign_key="historialabono.id")
    # Sugerencia automática calculada al recibir (no concilia sola)
    sugerido_tipo: Optional[str] = Field(default=None, max_length=10)  # PAGO | ABONO
    sugerido_id: Optional[int] = None
    conciliado_por: Optional[int] = Field(default=None, foreign_key="user.id")
    conciliado_en: Optional[datetime] = None
    nota: Optional[str] = Field(default=None, max_length=255)

    created_at: datetime = Field(default_factory=datetime.now)


class DeunaHeartbeat(SQLModel, table=True):
    __tablename__ = "deuna_heartbeat"

    sucursal_id: int = Field(foreign_key="sucursal.id", primary_key=True)
    ultimo: datetime = Field(default_factory=datetime.now)
    bateria: Optional[str] = Field(default=None, max_length=10)


class ConciliacionDeuna(SQLModel, table=True):
    """Vínculo transferencia Deuna -> pago/abono del paciente. Una transferencia puede cubrir
    varios pagos (p. ej. $40 = $20 + $20 de dos pacientes). Un pago solo puede estar en una."""
    __tablename__ = "conciliaciones_deuna"

    id: Optional[int] = Field(default=None, primary_key=True)
    deuna_id: int = Field(foreign_key="pagos_deuna.id", index=True)
    tipo: str = Field(max_length=10)  # PAGO | ABONO
    ref_id: int = Field(index=True)   # Pago.id o HistorialAbono.id
    monto: Decimal = Field(default=Decimal("0"), max_digits=10, decimal_places=2)
    creado_por: Optional[int] = Field(default=None, foreign_key="user.id")
    creado_en: datetime = Field(default_factory=datetime.now)


class BitacoraAuditoria(SQLModel, table=True):
    """Bitácora general: cada creación, modificación o eliminación de cualquier registro,
    más inicios de sesión, con el usuario que la hizo. Se llena automáticamente (bitacora.py)."""
    __tablename__ = "bitacora_auditoria"

    id: Optional[int] = Field(default=None, primary_key=True)
    fecha: datetime = Field(default_factory=datetime.now, index=True)
    usuario_id: Optional[int] = Field(default=None, index=True)
    usuario: Optional[str] = Field(default=None, max_length=100, index=True)
    sucursal_id: Optional[int] = Field(default=None, index=True)
    accion: str = Field(max_length=20, index=True)  # CREAR | MODIFICAR | ELIMINAR | SQL | LOGIN | LOGIN_FALLIDO
    tabla: Optional[str] = Field(default=None, max_length=60, index=True)
    registro_id: Optional[str] = Field(default=None, max_length=60, index=True)
    cambios: Optional[str] = Field(default=None)  # JSON
    ruta: Optional[str] = Field(default=None, max_length=255)
    ip: Optional[str] = Field(default=None, max_length=64)


# --- TAREAS Y MENSAJES INTERNOS (requerimientos entre usuarios) ---

class Tarea(SQLModel, table=True):
    """Requerimiento que un usuario asigna a uno o varios usuarios (estilo tareas de Outlook)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    titulo: str = Field(max_length=200)
    descripcion: Optional[str] = Field(default=None)
    creador_id: int = Field(foreign_key="user.id", index=True)
    prioridad: str = Field(default="NORMAL", max_length=10)  # NORMAL | ALTA | URGENTE
    fecha_limite: Optional[datetime] = Field(default=None, index=True)
    recordatorio_min: Optional[int] = None  # minutos antes de la fecha límite
    paciente_id: Optional[int] = Field(default=None, foreign_key="paciente.id")
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    cancelada: bool = Field(default=False)
    creado_en: datetime = Field(default_factory=datetime.now, index=True)
    actualizado_en: datetime = Field(default_factory=datetime.now)


class TareaAsignado(SQLModel, table=True):
    """Estado de la tarea para cada persona asignada."""
    id: Optional[int] = Field(default=None, primary_key=True)
    tarea_id: int = Field(foreign_key="tarea.id", index=True)
    usuario_id: int = Field(foreign_key="user.id", index=True)
    estado: str = Field(default="PENDIENTE", max_length=15)  # PENDIENTE | EN_PROCESO | COMPLETADA | RECHAZADA
    motivo: Optional[str] = Field(default=None, max_length=500)
    visto_en: Optional[datetime] = None
    actualizado_en: datetime = Field(default_factory=datetime.now)
    recordatorio_notificado: bool = Field(default=False)
    vencida_notificada: bool = Field(default=False)


class TareaComentario(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    tarea_id: int = Field(foreign_key="tarea.id", index=True)
    usuario_id: int = Field(foreign_key="user.id")
    texto: str
    creado_en: datetime = Field(default_factory=datetime.now)


class MensajeInterno(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    de_id: int = Field(foreign_key="user.id", index=True)
    para_id: int = Field(foreign_key="user.id", index=True)
    texto: str
    creado_en: datetime = Field(default_factory=datetime.now, index=True)
    leido_en: Optional[datetime] = None


class Notificacion(SQLModel, table=True):
    """Aviso para la campana del usuario. 'alertada' = ya se mostró el aviso emergente."""
    id: Optional[int] = Field(default=None, primary_key=True)
    usuario_id: int = Field(foreign_key="user.id", index=True)
    tipo: str = Field(max_length=25)  # TAREA_NUEVA | TAREA_COMENTARIO | TAREA_ESTADO | TAREA_RECORDATORIO | TAREA_VENCIDA | MENSAJE
    titulo: str = Field(max_length=200)
    texto: Optional[str] = Field(default=None, max_length=500)
    tarea_id: Optional[int] = Field(default=None, foreign_key="tarea.id")
    de_usuario_id: Optional[int] = Field(default=None, foreign_key="user.id")
    creado_en: datetime = Field(default_factory=datetime.now, index=True)
    leida_en: Optional[datetime] = None
    alertada: bool = Field(default=False)


# --- Contactos de Google (cuenta del WhatsApp de la clínica) ---------------
class GoogleContactosCuenta(SQLModel, table=True):
    """Cuenta de Google conectada. sucursal_id = None -> sirve para las clínicas sin cuenta propia."""
    __tablename__ = "google_contactos_cuenta"
    id: Optional[int] = Field(default=None, primary_key=True)
    sucursal_id: Optional[int] = Field(default=None, foreign_key="sucursal.id")
    email: str = Field(default="", max_length=255)
    refresh_token: str
    conectado_por: Optional[str] = Field(default=None, max_length=100)
    conectado_en: datetime = Field(default_factory=datetime.now)
    activo: bool = Field(default=True)


class GooglePacienteContacto(SQLModel, table=True):
    """Enlace paciente <-> contacto de Google y resultado de la última sincronización."""
    __tablename__ = "google_paciente_contacto"
    paciente_id: int = Field(foreign_key="paciente.id", primary_key=True)
    cuenta_id: Optional[int] = Field(default=None, foreign_key="google_contactos_cuenta.id")
    resource_name: Optional[str] = Field(default=None, max_length=100)  # people/c123...
    nombre_guardado: Optional[str] = Field(default=None, max_length=255)
    estado: str = Field(default="PENDIENTE", max_length=20)  # OK | OMITIDO | ERROR
    detalle: Optional[str] = Field(default=None, max_length=500)
    actualizado_en: datetime = Field(default_factory=datetime.now)


class GoogleContactosTrabajo(SQLModel, table=True):
    """Avance de una carga masiva (crear / actualizar contactos)."""
    __tablename__ = "google_contactos_trabajo"
    id: Optional[int] = Field(default=None, primary_key=True)
    cuenta_id: int = Field(foreign_key="google_contactos_cuenta.id")
    estado: str = Field(default="EN_CURSO", max_length=20)  # EN_CURSO | TERMINADO | ERROR
    total: int = 0
    creados: int = 0
    actualizados: int = 0
    errores: int = 0
    mensaje: Optional[str] = Field(default=None, max_length=2000)
    iniciado_por: Optional[str] = Field(default=None, max_length=100)
    iniciado_en: datetime = Field(default_factory=datetime.now)
    terminado_en: Optional[datetime] = None
