from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Literal
from datetime import date as DateType, time as TimeType

# Cada cuántos minutos se puede ofrecer un horario de inicio
IntervaloMinutos = Literal[15, 20, 30, 45, 60]

class ServicioBase(BaseModel):
    nombre:           str           = Field(max_length=100)
    descripcion:      Optional[str] = Field(None, max_length=1000)
    duracion_minutos: int
    precio:           float
    categoria_id:     Optional[int] = None
    # Horarios cada X minutos en la reserva online. None = cada 60.
    intervalo_minutos: Optional[IntervaloMinutos] = None
    # Profesionales que realizan este servicio (lado inverso de empleado.servicio_ids)
    empleado_ids:     List[int]     = []
    # Hora tope por profesional: {empleado_id: "15:00"}. Sin entrada = sin tope.
    horas_limite:     Dict[int, TimeType] = {}

class ServicioCreate(ServicioBase):
    pass

class ServicioUpdate(BaseModel):
    nombre:           Optional[str]   = None
    descripcion:      Optional[str]   = None
    duracion_minutos: Optional[int]   = None
    precio:           Optional[float] = None
    categoria_id:     Optional[int]   = None
    intervalo_minutos: Optional[IntervaloMinutos] = None
    empleado_ids:     Optional[List[int]] = None
    horas_limite:     Optional[Dict[int, Optional[TimeType]]] = None

class Servicio(ServicioBase):
    id: int
    # Derivados de la categoría: si es un evento especial, el servicio solo se
    # reserva en esas fechas. Son de solo lectura — se editan desde la categoría.
    es_evento_especial: bool           = False
    fechas_especiales:  List[DateType] = []

    class Config:
        from_attributes = True
